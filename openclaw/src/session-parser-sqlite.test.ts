/**
 * Regression tests for issue #384 bug 2: OpenClaw 2026.12.x moved session
 * transcripts from ~/.openclaw/agents/<id>/sessions/<sid>.jsonl into per-agent
 * SQLite databases (agents/<id>/agent/openclaw-agent.sqlite, registered in
 * state/openclaw.sqlite -> agent_databases), so scan/audit/dashboard reported
 * "No sessions found" on every migrated install.
 *
 * These tests build a fake migrated install with node:sqlite and pin:
 * - registry-based and filesystem-fallback database discovery
 * - session scanning, token totals, model and topic from transcript_events
 * - event_json rows parse identically to JSONL lines (migration copies lines)
 * - recency windows, JSONL/SQLite dedupe, and sqlite:// source refs
 */
import { test, expect, beforeEach, afterEach } from "bun:test";
import * as fs from "fs";
import * as path from "path";
import * as os from "os";

import {
  scanAllSessions,
  parseSession,
  parseSessionTurns,
  extractCostlyPrompts,
} from "./session-parser";
import {
  findAgentSqliteDatabases,
  findSqliteSessions,
  readSqliteSessionLines,
  sessionRefFromSource,
  sessionSourceFromRef,
} from "./session-sources";

// node:sqlite is typed locally in session-sources (the vendored @types/node
// predates it); here a minimal local surface does the same.
interface SqliteDb {
  exec(sql: string): void;
  prepare(sql: string): { run(...params: unknown[]): void };
  close(): void;
}
type SqliteCtor = new (path: string) => SqliteDb;

function sqliteCtor(): SqliteCtor | null {
  try {
    // eslint-disable-next-line @typescript-eslint/no-var-requires
    const mod = require("node:sqlite") as { DatabaseSync?: SqliteCtor };
    return mod.DatabaseSync ?? null;
  } catch {
    return null;
  }
}

const DatabaseSyncCtor = sqliteCtor();

let root: string;
let openclawDir: string;

beforeEach(() => {
  root = fs.mkdtempSync(path.join(os.tmpdir(), "oc-sqlite-test-"));
  openclawDir = path.join(root, ".openclaw");
});

afterEach(() => {
  fs.rmSync(root, { recursive: true, force: true });
});

const NOW = Date.now();

const EVENTS: unknown[] = [
  { type: "session", id: "sess-1", cwd: "/tmp/proj", timestamp: new Date(NOW - 3600_000).toISOString() },
  {
    type: "message",
    timestamp: new Date(NOW - 3500_000).toISOString(),
    message: { role: "user", content: [{ type: "text", text: "Refactor the parser for me please" }] },
  },
  {
    type: "message",
    timestamp: new Date(NOW - 3400_000).toISOString(),
    message: {
      role: "assistant",
      model: "claude-opus-4-8",
      usage: { inputTokens: 1200, outputTokens: 300 },
    },
  },
  {
    type: "message",
    timestamp: new Date(NOW - 3300_000).toISOString(),
    message: { role: "user", content: [{ type: "text", text: "thanks, ship it" }] },
  },
];

function makeInstall(opts: {
  registry?: boolean;
  events?: unknown[];
  updatedAt?: number;
  zstdRow?: boolean;
}): { agentDbPath: string } {
  const agentDbPath = path.join(openclawDir, "agents", "main", "agent", "openclaw-agent.sqlite");
  fs.mkdirSync(path.dirname(agentDbPath), { recursive: true });

  const db = new DatabaseSyncCtor!(agentDbPath);
  db.exec(
    "CREATE TABLE session_windows (session_id TEXT PRIMARY KEY, session_key TEXT NOT NULL, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL)"
  );
  db.exec(
    "CREATE TABLE transcript_events (session_id TEXT NOT NULL, seq INTEGER NOT NULL, event_json TEXT, created_at INTEGER NOT NULL, event_zstd BLOB, PRIMARY KEY (session_id, seq))"
  );
  const updatedAt = opts.updatedAt ?? NOW;
  db.prepare("INSERT INTO session_windows VALUES (?,?,?,?)").run(
    "sess-1",
    "agent:main:sess-1",
    NOW - 7200_000,
    updatedAt
  );
  (opts.events ?? EVENTS).forEach((record, i) => {
    if (opts.zstdRow && i === 2) {
      // eslint-disable-next-line @typescript-eslint/no-var-requires
      const zlib = require("node:zlib") as { zstdCompressSync?: (b: Uint8Array) => Uint8Array };
      const blob = zlib.zstdCompressSync
        ? zlib.zstdCompressSync(Buffer.from(JSON.stringify(record)))
        : Buffer.from("garbage");
      db.prepare(
        "INSERT INTO transcript_events (session_id, seq, event_json, created_at, event_zstd) VALUES (?,?,NULL,?,?)"
      ).run("sess-1", i + 1, NOW - 3500_000 + i * 1000, blob);
    } else {
      db.prepare(
        "INSERT INTO transcript_events (session_id, seq, event_json, created_at) VALUES (?,?,?,?)"
      ).run("sess-1", i + 1, JSON.stringify(record), NOW - 3500_000 + i * 1000);
    }
  });
  db.close();

  if (opts.registry !== false) {
    fs.mkdirSync(path.join(openclawDir, "state"), { recursive: true });
    const reg = new DatabaseSyncCtor!(path.join(openclawDir, "state", "openclaw.sqlite"));
    reg.exec(
      "CREATE TABLE agent_databases (agent_id TEXT NOT NULL, path TEXT NOT NULL, schema_version INTEGER NOT NULL, last_seen_at INTEGER NOT NULL, size_bytes INTEGER, PRIMARY KEY (agent_id))"
    );
    reg.prepare("INSERT INTO agent_databases VALUES (?,?,?,?,?)").run(
      "main",
      agentDbPath,
      43,
      NOW,
      null
    );
    reg.close();
  }

  return { agentDbPath };
}

function skipWithoutSqlite(): boolean {
  return DatabaseSyncCtor === null;
}

test("discovers the agent database via the state registry", () => {
  if (skipWithoutSqlite()) return;
  const { agentDbPath } = makeInstall({});
  const dbs = findAgentSqliteDatabases(openclawDir);
  expect(dbs).toEqual([{ agentName: "main", dbPath: agentDbPath }]);
});

test("discovers the agent database by filesystem when the registry is missing", () => {
  if (skipWithoutSqlite()) return;
  const { agentDbPath } = makeInstall({ registry: false });
  const dbs = findAgentSqliteDatabases(openclawDir);
  expect(dbs).toEqual([{ agentName: "main", dbPath: agentDbPath }]);
});

test("findSqliteSessions lists recent sessions newest-first", () => {
  if (skipWithoutSqlite()) return;
  const { agentDbPath } = makeInstall({});
  const sessions = findSqliteSessions(agentDbPath, 30);
  expect(sessions.map((s) => s.sessionId)).toEqual(["sess-1"]);
});

test("findSqliteSessions respects the recency window", () => {
  if (skipWithoutSqlite()) return;
  const { agentDbPath } = makeInstall({ updatedAt: NOW - 40 * 86400_000 });
  expect(findSqliteSessions(agentDbPath, 30)).toEqual([]);
  expect(findSqliteSessions(agentDbPath, 60).map((s) => s.sessionId)).toEqual(["sess-1"]);
});

test("readSqliteSessionLines returns the transcript rows in seq order", () => {
  if (skipWithoutSqlite()) return;
  const { agentDbPath } = makeInstall({});
  const lines = readSqliteSessionLines(agentDbPath, "sess-1");
  expect(lines).not.toBeNull();
  expect(lines!.length).toBe(EVENTS.length);
  expect(JSON.parse(lines![1]).message.role).toBe("user");
});

test("scanAllSessions parses a sqlite-only install (bug: reported 0 sessions)", () => {
  if (skipWithoutSqlite()) return;
  makeInstall({});
  const runs = scanAllSessions(openclawDir, 30);
  expect(runs.length).toBe(1);
  const run = runs[0];
  expect(run.sessionId).toBe("sess-1");
  expect(run.agentName).toBe("main");
  expect(run.tokens.input).toBe(1200);
  expect(run.tokens.output).toBe(300);
  expect(run.model).toBe("opus");
  expect(run.messageCount).toBe(3);
  expect(run.topic).toBe("Refactor the parser for me please");
  expect(run.sourcePath.startsWith("sqlite://")).toBe(true);
});

test("a session present in both JSONL and SQLite parses once", () => {
  if (skipWithoutSqlite()) return;
  makeInstall({});
  const sessionsDir = path.join(openclawDir, "agents", "main", "sessions");
  fs.mkdirSync(sessionsDir, { recursive: true });
  fs.writeFileSync(
    path.join(sessionsDir, "sess-1.jsonl"),
    EVENTS.map((e) => JSON.stringify(e)).join("\n") + "\n"
  );
  const runs = scanAllSessions(openclawDir, 30);
  expect(runs.length).toBe(1);
  expect(runs[0].sourcePath.endsWith(".jsonl")).toBe(true);
});

test("source refs round-trip and drive parseSession/Turns/CostlyPrompts", () => {
  if (skipWithoutSqlite()) return;
  const { agentDbPath } = makeInstall({});
  const ref = sessionRefFromSource({ kind: "sqlite", dbPath: agentDbPath, sessionId: "sess-1" });
  const source = sessionSourceFromRef(ref);
  expect(source).toEqual({ kind: "sqlite", dbPath: agentDbPath, sessionId: "sess-1" });

  const run = parseSession(ref, "main", openclawDir);
  expect(run).not.toBeNull();
  expect(run!.tokens.input).toBe(1200);

  const turns = parseSessionTurns(ref, openclawDir);
  expect(turns.length).toBeGreaterThan(0);
  expect(turns.reduce((n, t) => n + t.inputTokens, 0)).toBe(1200);

  const prompts = extractCostlyPrompts(ref, 3, openclawDir);
  expect(prompts.length).toBe(1);
  expect(prompts[0].text).toContain("Refactor the parser");
});

test("zstd-compressed rows decode when the runtime offers zstd", () => {
  if (skipWithoutSqlite()) return;
  // eslint-disable-next-line @typescript-eslint/no-var-requires
  const zlib = require("node:zlib") as { zstdCompressSync?: unknown; zstdDecompressSync?: unknown };
  const { agentDbPath } = makeInstall({ zstdRow: true });
  const lines = readSqliteSessionLines(agentDbPath, "sess-1");
  expect(lines).not.toBeNull();
  if (typeof zlib.zstdDecompressSync === "function") {
    expect(lines!.length).toBe(EVENTS.length);
    expect(JSON.parse(lines![2]).message.usage.inputTokens).toBe(1200);
  } else {
    // Runtime without zstd: the compressed row is skipped, the rest parses.
    expect(lines!.length).toBe(EVENTS.length - 1);
  }
});

test("unreadable or missing databases degrade to empty, never throw", () => {
  if (skipWithoutSqlite()) return;
  expect(findAgentSqliteDatabases(path.join(root, "nothing"))).toEqual([]);
  expect(findSqliteSessions(path.join(root, "nope.sqlite"), 30)).toEqual([]);
  expect(readSqliteSessionLines(path.join(root, "nope.sqlite"), "sess-1")).toBeNull();
  fs.mkdirSync(path.join(openclawDir, "state"), { recursive: true });
  fs.writeFileSync(path.join(openclawDir, "state", "openclaw.sqlite"), "not a database");
  expect(() => findAgentSqliteDatabases(openclawDir)).not.toThrow();
});

// Torture room (5.13.88): the size guard must match the JSONL reader, which
// skips a session over 50 MB. The SQLite reader used to load every row with
// .all() and then return a truncated prefix as if it were the whole session.
function appendRows(dbPath: string, rows: Array<{ json?: string; zstd?: Uint8Array }>): void {
  const db = new DatabaseSyncCtor!(dbPath);
  const insert = db.prepare(
    "INSERT INTO transcript_events (session_id, seq, event_json, created_at, event_zstd) VALUES (?,?,?,?,?)"
  );
  rows.forEach((row, i) =>
    insert.run("sess-1", 1000 + i, row.json ?? null, NOW, row.zstd ?? null)
  );
  db.close();
}

test("a session over the 50 MB guard is skipped, not truncated", () => {
  if (skipWithoutSqlite()) return;
  const { agentDbPath } = makeInstall({});
  const pad = "x".repeat(1024 * 1024);
  appendRows(
    agentDbPath,
    Array.from({ length: 52 }, () => ({ json: JSON.stringify({ type: "message", pad }) }))
  );
  expect(readSqliteSessionLines(agentDbPath, "sess-1")).toBeNull();
});

test("a compressed row that would decode past the guard skips the session", () => {
  if (skipWithoutSqlite()) return;
  // eslint-disable-next-line @typescript-eslint/no-var-requires
  const zlib = require("node:zlib") as {
    zstdCompressSync?: (b: Uint8Array) => Uint8Array;
    zstdDecompressSync?: unknown;
  };
  if (!zlib.zstdCompressSync || typeof zlib.zstdDecompressSync !== "function") return;
  const { agentDbPath } = makeInstall({});
  const bomb = zlib.zstdCompressSync(Buffer.alloc(51 * 1024 * 1024, 0x61));
  appendRows(agentDbPath, [{ zstd: bomb }]);
  expect(readSqliteSessionLines(agentDbPath, "sess-1")).toBeNull();
});

test("the guard counts bytes, like the JSONL reader, not UTF-16 characters", () => {
  if (skipWithoutSqlite()) return;
  const { agentDbPath } = makeInstall({});
  // 18M CJK characters: well under 50M characters, ~54 MB of UTF-8.
  const pad = "\u6f22".repeat(18 * 1024 * 1024);
  appendRows(agentDbPath, [{ json: JSON.stringify({ type: "message", pad }) }]);
  expect(readSqliteSessionLines(agentDbPath, "sess-1")).toBeNull();
});

test("a compressed row that cannot be decoded makes the session unreadable, not shorter", () => {
  if (skipWithoutSqlite()) return;
  const { agentDbPath } = makeInstall({});
  appendRows(agentDbPath, [{ zstd: new Uint8Array([1, 2, 3, 4, 5, 6, 7, 8]) }]);
  expect(readSqliteSessionLines(agentDbPath, "sess-1")).toBeNull();
});

test("an empty compressed blob is an empty row, not an unreadable session", () => {
  if (skipWithoutSqlite()) return;
  const { agentDbPath } = makeInstall({});
  const before = readSqliteSessionLines(agentDbPath, "sess-1");
  appendRows(agentDbPath, [{ zstd: new Uint8Array(0) }]);
  expect(readSqliteSessionLines(agentDbPath, "sess-1")).toStrictEqual(before);
});

test("a locked database reads as unreadable (null), not as an empty session", () => {
  if (skipWithoutSqlite()) return;
  const { agentDbPath } = makeInstall({});
  const writer = new DatabaseSyncCtor!(agentDbPath);
  writer.exec("BEGIN EXCLUSIVE");
  try {
    expect(readSqliteSessionLines(agentDbPath, "sess-1")).toBeNull();
  } finally {
    writer.exec("ROLLBACK");
    writer.close();
  }
  expect(readSqliteSessionLines(agentDbPath, "sess-1")!.length).toBe(EVENTS.length);
});

test('SQLite native usage produces the same session and turn cost', () => {
  if (skipWithoutSqlite()) return;
  const assistant = EVENTS[2] as { message: Record<string, unknown> };
  makeInstall({ events: [...EVENTS.slice(0, 2), { ...assistant, message: { ...assistant.message,
    usage: { input: 73, output: 19, cacheRead: 121, cacheWrite: 7, totalTokens: 220 },
  } }, EVENTS[3]] });
  const [run] = scanAllSessions(openclawDir, 30);
  const [turn] = parseSessionTurns(run.sourcePath, openclawDir);
  expect(run.tokens).toEqual({ input: 73, output: 19, cacheRead: 121, cacheWrite: 7 });
  expect([turn.inputTokens, turn.outputTokens, turn.cacheRead, turn.cacheCreation]).toEqual([73, 19, 121, 7]);
  expect(run.costUsd).toBeGreaterThan(0);
  expect(turn.costUsd).toBeCloseTo(run.costUsd, 10);
  const [prompt] = extractCostlyPrompts(run.sourcePath, 1, openclawDir);
  expect(prompt.freshInput).toBe(73);
  expect(prompt.tokensIn).toBe(201);
});
