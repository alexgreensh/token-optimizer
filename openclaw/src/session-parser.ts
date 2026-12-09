/**
 * OpenClaw session parser.
 *
 * Reads sessions from both storage generations:
 * - Legacy JSONL: ~/.openclaw/agents/{agentId}/sessions/{sessionId}.jsonl
 * - SQLite (OpenClaw 2026.12.x+): per-agent
 *   ~/.openclaw/agents/{agentId}/agent/openclaw-agent.sqlite, registered in
 *   ~/.openclaw/state/openclaw.sqlite (table agent_databases). Transcript rows
 *   live in transcript_events(session_id, seq, event_json | event_zstd) and
 *   carry the SAME record shape as a JSONL line (the migration copies the
 *   lines verbatim), so both sources feed one parse path.
 *
 * OpenClaw record differences from Claude Code:
 * - Token fields: inputTokens, outputTokens, totalTokens (no cache breakdown)
 * - Agent-scoped: sessions live under agent directories
 * - No subagent nesting (agents are top-level)
 */

import * as fs from "fs";
import * as path from "path";
import { AgentRun, TokenBreakdown, Outcome, TurnData, CostlyPrompt } from "./models";
import { normalizeModelName, calculateCost, unknownDayBasis } from "./pricing";

interface UsageBucket {
  input: number;
  output: number;
  cacheRead: number;
  cacheWrite: number;
  cacheWrite1h: number;
  cacheWrite5m: number;
  model: string; at: string | null; // at: this record's own stamp (UTC day picks a dated card)
}

const HOME = process.env.HOME ?? process.env.USERPROFILE ?? "";
const OPENCLAW_DIRS = [
  path.join(HOME, ".openclaw"),
  path.join(HOME, ".clawdbot"),
  path.join(HOME, ".moltbot"),
];

/**
 * Find the first existing OpenClaw data directory.
 */
export function findOpenClawDir(): string | null {
  for (const dir of OPENCLAW_DIRS) {
    if (fs.existsSync(dir)) return dir;
  }
  return null;
}

/**
 * Discover all agent directories under the OpenClaw data root.
 */
export function listAgents(openclawDir: string): string[] {
  const agentsDir = path.join(openclawDir, "agents");
  if (!fs.existsSync(agentsDir)) return [];

  try {
    return fs
      .readdirSync(agentsDir, { withFileTypes: true })
      .filter((d) => d.isDirectory())
      .map((d) => d.name);
  } catch {
    return [];
  }
}

/**
 * Find all session JSONL files for a given agent, optionally filtered by age.
 *
 * Returns array of { filePath, agentName, sessionId, mtime } sorted newest-first.
 */
export function findSessionFiles(
  openclawDir: string,
  agentName: string,
  days: number = 30
): Array<{
  filePath: string;
  agentName: string;
  sessionId: string;
  mtime: number;
}> {
  const sessionsDir = path.join(openclawDir, "agents", agentName, "sessions");
  if (!fs.existsSync(sessionsDir)) return [];

  const cutoff = Date.now() - days * 86400 * 1000;
  const results: Array<{
    filePath: string;
    agentName: string;
    sessionId: string;
    mtime: number;
  }> = [];

  try {
    const files = fs.readdirSync(sessionsDir);
    for (const file of files) {
      if (!file.endsWith(".jsonl")) continue;

      const filePath = path.join(sessionsDir, file);
      try {
        const stat = fs.statSync(filePath);
        if (stat.mtimeMs >= cutoff) {
          results.push({
            filePath,
            agentName,
            sessionId: path.basename(file, ".jsonl"),
            mtime: stat.mtimeMs,
          });
        }
      } catch {
        continue;
      }
    }
  } catch {
    return [];
  }

  results.sort((a, b) => b.mtime - a.mtime);
  return results;
}

// ---------------------------------------------------------------------------
// SQLite session storage (OpenClaw 2026.12.x+)
// ---------------------------------------------------------------------------

/**
 * Where one session's transcript lives. JSONL sources are whole files; SQLite
 * sources address one session's rows inside a per-agent database.
 */
export type SessionSource =
  | { kind: "jsonl"; filePath: string; sessionId: string }
  | { kind: "sqlite"; dbPath: string; sessionId: string };

/** Minimal node:sqlite surface, typed locally: @types/node predates node:sqlite. */
interface SqliteStatement {
  all(...params: unknown[]): unknown[];
}
interface SqliteDatabase {
  prepare(sql: string): SqliteStatement;
  close(): void;
}
type SqliteModule = {
  DatabaseSync: new (path: string, options?: { readOnly?: boolean }) => SqliteDatabase;
};

let sqliteModule: SqliteModule | null | undefined;

/**
 * node:sqlite is built in on node >= 22.5 (flagged on early 22.x, unflagged
 * from 22.13 / 23.4). On runtimes without it the parser stays JSONL-only
 * instead of failing the whole scan.
 */
function loadSqlite(): SqliteModule | null {
  if (sqliteModule !== undefined) return sqliteModule;
  try {
    sqliteModule = require("node:sqlite") as SqliteModule;
  } catch {
    sqliteModule = null;
  }
  return sqliteModule;
}

function openReadOnlyDb(dbPath: string): SqliteDatabase | null {
  const sqlite = loadSqlite();
  if (!sqlite) return null;
  try {
    return new sqlite.DatabaseSync(dbPath, { readOnly: true });
  } catch {
    return null;
  }
}

function tableExists(db: SqliteDatabase, name: string): boolean {
  try {
    return (
      db.prepare("SELECT name FROM sqlite_master WHERE type = 'table' AND name = ?").all(name)
        .length > 0
    );
  } catch {
    return false;
  }
}

function tableColumns(db: SqliteDatabase, name: string): Set<string> {
  const cols = new Set<string>();
  try {
    // PRAGMA does not accept bound parameters; the name is an internal constant.
    for (const row of db.prepare(`PRAGMA table_info(${JSON.stringify(name)})`).all()) {
      const n = (row as Record<string, unknown>).name;
      if (typeof n === "string") cols.add(n);
    }
  } catch {
    /* ignore */
  }
  return cols;
}

/** Tolerate both millisecond and second epoch stamps. */
function epochMs(v: unknown): number {
  const n = Number(v);
  if (!Number.isFinite(n) || n <= 0) return 0;
  return n < 1e12 ? n * 1000 : n;
}

function zstdDecompressToString(buf: Uint8Array): string | null {
  try {
    const zlib = require("node:zlib") as Record<string, unknown>;
    const fn = zlib.zstdDecompressSync as ((b: Uint8Array) => Uint8Array) | undefined;
    if (typeof fn !== "function") return null;
    return Buffer.from(fn(buf)).toString("utf-8");
  } catch {
    return null;
  }
}

/**
 * Locate every per-agent transcript database on this install: first via the
 * OpenClaw 2026.12.x registry (state/openclaw.sqlite -> agent_databases), then
 * by filesystem discovery so an install with a missing registry row still
 * scans. Databases that no longer exist on disk are skipped.
 */
export function findAgentSqliteDatabases(
  openclawDir: string
): Array<{ agentName: string; dbPath: string }> {
  const results: Array<{ agentName: string; dbPath: string }> = [];
  const seen = new Set<string>();
  const add = (agentName: string, dbPath: string): void => {
    if (!agentName || !dbPath) return;
    const resolved = path.resolve(dbPath);
    if (seen.has(resolved)) return;
    if (!fs.existsSync(resolved)) return;
    seen.add(resolved);
    results.push({ agentName, dbPath: resolved });
  };

  const registry = openReadOnlyDb(path.join(openclawDir, "state", "openclaw.sqlite"));
  if (registry) {
    try {
      if (tableExists(registry, "agent_databases")) {
        const cols = tableColumns(registry, "agent_databases");
        if (cols.has("agent_id") && cols.has("path")) {
          for (const row of registry.prepare("SELECT agent_id, path FROM agent_databases").all()) {
            const r = row as Record<string, unknown>;
            add(String(r.agent_id ?? ""), String(r.path ?? ""));
          }
        }
      }
    } catch {
      /* registry unreadable: fall through to filesystem discovery */
    } finally {
      try {
        registry.close();
      } catch {
        /* ignore */
      }
    }
  }

  try {
    const agentsDir = path.join(openclawDir, "agents");
    for (const agent of listAgents(openclawDir)) {
      add(agent, path.join(agentsDir, agent, "agent", "openclaw-agent.sqlite"));
    }
  } catch {
    /* ignore */
  }

  return results;
}

/**
 * Sessions with activity inside the given day window, newest first. Recency
 * comes from session_windows.updated_at when that table exists, otherwise
 * from the newest transcript_events row per session.
 */
export function findSqliteSessions(
  dbPath: string,
  days: number = 30
): Array<{ sessionId: string; mtime: number }> {
  const cutoff = Date.now() - days * 86400 * 1000;
  const out: Array<{ sessionId: string; mtime: number }> = [];
  const db = openReadOnlyDb(dbPath);
  if (!db) return out;
  try {
    // session_windows is authoritative when present: an install whose sessions
    // are all outside the window must stay empty, not fall through to the
    // transcript_events fallback.
    let windowsUsable = false;
    if (tableExists(db, "session_windows")) {
      const cols = tableColumns(db, "session_windows");
      windowsUsable = cols.has("session_id") && cols.has("updated_at");
      if (windowsUsable) {
        for (const row of db.prepare("SELECT session_id, updated_at FROM session_windows").all()) {
          const r = row as Record<string, unknown>;
          const sessionId = String(r.session_id ?? "");
          const mtime = epochMs(r.updated_at);
          if (sessionId && mtime >= cutoff) out.push({ sessionId, mtime });
        }
      }
    }
    if (!windowsUsable && tableExists(db, "transcript_events")) {
      for (const row of db
        .prepare("SELECT session_id, MAX(created_at) AS last FROM transcript_events GROUP BY session_id")
        .all()) {
        const r = row as Record<string, unknown>;
        const sessionId = String(r.session_id ?? "");
        const mtime = epochMs(r.last);
        if (sessionId && mtime >= cutoff) out.push({ sessionId, mtime });
      }
    }
  } catch {
    /* partial read: return what resolved */
  } finally {
    try {
      db.close();
    } catch {
      /* ignore */
    }
  }
  out.sort((a, b) => b.mtime - a.mtime);
  return out;
}

/** True when the agent database holds any transcript rows for this session. */
export function sqliteSessionExists(dbPath: string, sessionId: string): boolean {
  const db = openReadOnlyDb(dbPath);
  if (!db) return false;
  try {
    if (tableExists(db, "session_windows")) {
      const rows = db
        .prepare("SELECT session_id FROM session_windows WHERE session_id = ? LIMIT 1")
        .all(sessionId);
      if (rows.length > 0) return true;
    }
    if (tableExists(db, "transcript_events")) {
      return (
        db.prepare("SELECT seq FROM transcript_events WHERE session_id = ? LIMIT 1").all(sessionId)
          .length > 0
      );
    }
    return false;
  } catch {
    return false;
  } finally {
    try {
      db.close();
    } catch {
      /* ignore */
    }
  }
}

const SQLITE_MAX_TOTAL_BYTES = 50 * 1024 * 1024; // same OOM guard as the JSONL 50MB cap

/**
 * Read one session's transcript rows from the agent database as JSONL-line
 * strings, in seq order. event_json rows pass through verbatim (the SQLite
 * migration copied the JSONL lines unchanged); event_zstd rows decompress
 * through zlib when the runtime offers zstd, and are skipped otherwise.
 */
export function readSqliteSessionLines(dbPath: string, sessionId: string): string[] | null {
  const db = openReadOnlyDb(dbPath);
  if (!db) return null;
  const lines: string[] = [];
  try {
    if (!tableExists(db, "transcript_events")) return null;
    const cols = tableColumns(db, "transcript_events");
    if (!cols.has("session_id") || !cols.has("seq")) return null;
    const hasJson = cols.has("event_json");
    const hasZstd = cols.has("event_zstd");
    if (!hasJson && !hasZstd) return null;
    const select = `SELECT seq, ${hasJson ? "event_json" : "NULL AS event_json"}, ${
      hasZstd ? "event_zstd" : "NULL AS event_zstd"
    } FROM transcript_events WHERE session_id = ? ORDER BY seq`;
    let total = 0;
    for (const row of db.prepare(select).all(sessionId)) {
      const r = row as Record<string, unknown>;
      let line: string | null = null;
      if (typeof r.event_json === "string") line = r.event_json;
      else if (r.event_zstd != null) line = zstdDecompressToString(r.event_zstd as Uint8Array);
      if (line === null) continue;
      total += line.length;
      if (total > SQLITE_MAX_TOTAL_BYTES) break;
      lines.push(line);
    }
  } catch {
    /* partial read: parse what decoded */
  } finally {
    try {
      db.close();
    } catch {
      /* ignore */
    }
  }
  return lines;
}

/** Stable string form of a SessionSource, used as AgentRun.sourcePath. */
export function sessionRefFromSource(source: SessionSource): string {
  return source.kind === "jsonl"
    ? source.filePath
    : `${SQLITE_REF_PREFIX}${encodeURIComponent(source.dbPath)}#${encodeURIComponent(source.sessionId)}`;
}

const SQLITE_REF_PREFIX = "sqlite://";

/** Inverse of sessionRefFromSource; plain paths map to a JSONL source. */
export function sessionSourceFromRef(ref: string): SessionSource | null {
  if (!ref.startsWith(SQLITE_REF_PREFIX)) {
    return { kind: "jsonl", filePath: ref, sessionId: path.basename(ref, ".jsonl") };
  }
  const hash = ref.indexOf("#");
  if (hash < 0) return null;
  const dbPath = decodeURIComponent(ref.slice(SQLITE_REF_PREFIX.length, hash));
  const sessionId = decodeURIComponent(ref.slice(hash + 1));
  if (!dbPath || !sessionId) return null;
  return { kind: "sqlite", dbPath, sessionId };
}

/** Read a session's lines from either storage generation. */
export function readSessionLines(source: SessionSource): string[] | null {
  if (source.kind === "sqlite") return readSqliteSessionLines(source.dbPath, source.sessionId);
  try {
    const stat = fs.statSync(source.filePath);
    if (stat.size > 50 * 1024 * 1024) return null; // Skip files >50MB to prevent OOM
    return fs.readFileSync(source.filePath, "utf-8").split("\n");
  } catch {
    return null;
  }
}

/** readSessionLines for callers holding a path or a sqlite:// ref. */
function readLinesFromRef(ref: string): string[] | null {
  const source = sessionSourceFromRef(ref);
  return source ? readSessionLines(source) : null;
}

/**
 * Every session of one agent inside the day window, from both storage
 * generations. A session present in both (e.g. mid-migration) parses once,
 * from JSONL.
 */
export function findSessionSources(
  openclawDir: string,
  agentName: string,
  days: number = 30,
  agentDbs?: Array<{ agentName: string; dbPath: string }>
): Array<{ source: SessionSource; agentName: string; sessionId: string; mtime: number }> {
  const results: Array<{
    source: SessionSource;
    agentName: string;
    sessionId: string;
    mtime: number;
  }> = [];
  const seen = new Set<string>();

  for (const f of findSessionFiles(openclawDir, agentName, days)) {
    seen.add(f.sessionId);
    results.push({
      source: { kind: "jsonl", filePath: f.filePath, sessionId: f.sessionId },
      agentName: f.agentName,
      sessionId: f.sessionId,
      mtime: f.mtime,
    });
  }

  const dbs = agentDbs ?? findAgentSqliteDatabases(openclawDir);
  for (const { agentName: dbAgent, dbPath } of dbs) {
    if (dbAgent !== agentName) continue;
    for (const { sessionId, mtime } of findSqliteSessions(dbPath, days)) {
      if (seen.has(sessionId)) continue;
      seen.add(sessionId);
      results.push({
        source: { kind: "sqlite", dbPath, sessionId },
        agentName,
        sessionId,
        mtime,
      });
    }
  }

  results.sort((a, b) => b.mtime - a.mtime);
  return results;
}

/**
 * Parse a line of JSON safely. Returns null on any error.
 */
function parseLine(line: string): Record<string, unknown> | null {
  try {
    const trimmed = line.trim();
    if (!trimmed) return null;
    return JSON.parse(trimmed) as Record<string, unknown>;
  } catch {
    return null;
  }
}

/**
 * Coerce a usage token field to a non-negative, finite number.
 *
 * Corrupt or hand-edited JSONL can carry negative, NaN, Infinity, string, or
 * otherwise non-numeric token counts. The `?? 0` coalescing elsewhere only
 * catches undefined/null, so a single bad line would otherwise flow straight
 * into the running totals and the cost computation, poisoning the whole
 * session's numbers. Values are coerced with Number() first so a string-typed
 * count ("1234") is recovered rather than discarded -- matching the numClamp()
 * boundary savings.ts already applies to its own inputs.
 */
function nonNeg(value: unknown): number {
  const n = typeof value === "number" ? value : Number(value);
  return Number.isFinite(n) && n > 0 ? n : 0;
}

/** Common prefixes to strip before extracting a topic. */
const TOPIC_STRIP_PREFIXES = [
  "implement the following plan:",
  "implement the following:",
  "implement this plan:",
  "you are implementing unit",
  "you are implementing",
  "complete the following:",
  "please implement:",
  "task:",
  "goal:",
];

/**
 * Extract a short human-readable topic from raw user message text.
 *
 * Strategy (mirrors Python _extract_topic):
 * 1. Strip common boilerplate prefixes (case-insensitive).
 * 2. Return the first markdown heading (## or #) if present.
 * 3. Otherwise return the first non-empty sentence (up to the first period/newline).
 * 4. Truncate to 120 characters.
 */
export function extractTopic(text: string): string {
  let s = text.trim();
  if (!s) return "";

  // Strip boilerplate prefixes (longest match first via sort)
  const lower = s.toLowerCase();
  for (const prefix of TOPIC_STRIP_PREFIXES) {
    if (lower.startsWith(prefix)) {
      s = s.slice(prefix.length).trimStart();
      break;
    }
  }

  // Look for first markdown heading
  const headingMatch = s.match(/^#{1,2}\s+(.+)/m);
  if (headingMatch) {
    const heading = headingMatch[1].trim();
    return heading.length > 120 ? heading.slice(0, 120) : heading;
  }

  // Fall back to first sentence (split on period or newline)
  const sentenceMatch = s.match(/^([^.\n]+)/);
  const sentence = sentenceMatch ? sentenceMatch[1].trim() : s;
  return sentence.length > 120 ? sentence.slice(0, 120) : sentence;
}

/**
 * Extract the text content from a user JSONL record.
 * Handles both string content and content-block arrays.
 */
function extractUserMessageText(record: Record<string, unknown>): string {
  const msg = record.message as Record<string, unknown> | undefined;
  const content = msg?.content ?? record.content;

  if (typeof content === "string") return content;

  if (Array.isArray(content)) {
    const parts: string[] = [];
    for (const block of content) {
      if (typeof block === "string") {
        parts.push(block);
      } else if (
        typeof block === "object" &&
        block !== null &&
        (block as Record<string, unknown>).type === "text"
      ) {
        const txt = (block as Record<string, unknown>).text;
        if (typeof txt === "string") parts.push(txt);
      }
    }
    return parts.join(" ").trim();
  }

  return "";
}

// Harness-written user text (same rule as measure.py _task_user_text, #288):
// never a session topic.
const HARNESS_TOPIC_PREFIXES = [
  "<local-command-caveat>", "<local-command-stdout>", "<local-command-stderr>",
  "<task-notification>", "[SYSTEM NOTIFICATION", "[Request interrupted by user",
  "Your response above was cut off mid-stream",
];
const LOCAL_SLASH_COMMANDS = new Set([
  "add-dir", "agents", "bug", "clear", "compact", "config", "context", "continue",
  "cost", "doctor", "exit", "export", "fast", "feedback", "help", "hooks", "ide",
  "init", "login", "logout", "mcp", "memory", "model", "output-style",
  "permissions", "privacy-settings", "quit", "release-notes", "resume", "rewind",
  "settings", "stats", "status", "statusline", "terminal-setup", "theme",
  "upgrade", "usage", "vim",
]);

/** User text that can name the session, or "" for harness/meta records. */
export function topicUserText(record: Record<string, unknown>): string {
  if (record.isMeta || record.isCompactSummary) return "";
  let text = extractUserMessageText(record).trim();
  while (text.startsWith("<system-reminder>")) {
    const end = text.indexOf("</system-reminder>");
    text = end < 0 ? "" : text.slice(end + "</system-reminder>".length).trim();
  }
  if (!text || HARNESS_TOPIC_PREFIXES.some((p) => text.startsWith(p))) return "";
  if (/^<command-(name|message|args)>/.test(text)) {
    const name = /<command-name>\s*\/?\s*([A-Za-z0-9:_+.-]+)\s*<\/command-name>/.exec(text);
    if (!name) return "";
    const args = (/<command-args>([\s\S]*?)<\/command-args>/.exec(text)?.[1] ?? "").trim();
    const cmd = name[1].toLowerCase();
    if (cmd === "compact" || cmd === "clear") return "";
    if (!args && LOCAL_SLASH_COMMANDS.has(cmd)) return "";
    return "/" + name[1] + (args ? " " + args : "");
  }
  return text;
}

/**
 * Normalize a record's discriminator to a Claude-Code-style role.
 *
 * OpenClaw writes conversation lines as { type: "message", message: { role } }
 * with the role NESTED, alongside type:"session"/"compaction"/"reset" markers
 * (verified against openclaw/skills/session-logs/SKILL.md, whose own jq recipe
 * filters on `.message.role`). Legacy Claude-Code-style logs instead put the
 * role at the top level as type:"user"/"assistant". Return the effective role
 * so the downstream user/assistant gates match both shapes. Non-message marker
 * lines return their raw type (e.g. "session"), which never matches a role
 * gate and is therefore skipped, exactly as before.
 */
function normalizedType(record: Record<string, unknown>): string | undefined {
  const t = record.type as string | undefined;
  if (t === "message") {
    const msg = record.message as Record<string, unknown> | undefined;
    return msg?.role as string | undefined; // "user" | "assistant" | "toolResult"
  }
  return t;
}

/**
 * Parse a single OpenClaw session JSONL file into an AgentRun.
 *
 * OpenClaw JSONL format:
 * - Conversation lines are { type: "message", message: { role, content, usage } }
 *   with the role nested; metadata/markers use type:"session"/"compaction"/"reset"
 * - Legacy Claude-Code-style logs use a top-level type:"user"/"assistant"
 * - normalizedType() reconciles both; token data lives under message.usage
 */
export function parseSession(
  filePath: string,
  agentName: string,
  openclawDir?: string
): AgentRun | null {
  const source = sessionSourceFromRef(filePath);
  if (!source) return null;
  return parseSessionSource(source, agentName, openclawDir);
}

/**
 * Parse a single OpenClaw session from either storage generation into an
 * AgentRun. sourcePath in the result is the source's stable ref form (the
 * file path for JSONL, a sqlite:// URI for database rows).
 */
export function parseSessionSource(
  source: SessionSource,
  agentName: string,
  openclawDir?: string
): AgentRun | null {
  const lines = readSessionLines(source);
  if (!lines) return null;
  return parseSessionLines(lines, source.sessionId, sessionRefFromSource(source), agentName, openclawDir);
}

function parseSessionLines(
  lines: string[],
  sessionId: string,
  sourcePath: string,
  agentName: string,
  openclawDir?: string
): AgentRun | null {
  let totalInput = 0;
  let totalOutput = 0;
  let totalCacheRead = 0;
  let totalCacheWrite = 0;
  let totalCacheWrite1h = 0;
  let totalCacheWrite5m = 0;
  let exactCostUsd = 0;
  let pricedUsageSeen = false;
  let messageCount = 0;
  const requestUsage = new Map<string, UsageBucket>();
  const modelUsage: Map<string, number> = new Map();
  const modelTokenBuckets: NonNullable<AgentRun["modelTokenBuckets"]> = Object.create(null);
  const toolsUsed: Set<string> = new Set();
  let firstTs: Date | null = null;
  let lastTs: Date | null = null;
  let firstUserText: string | null = null;

  for (const line of lines) {
    const record = parseLine(line);
    if (!record) continue;

    // Timestamp
    const tsRaw = record.timestamp as string | undefined;
    if (tsRaw) {
      try {
        const ts = new Date(tsRaw);
        if (!isNaN(ts.getTime())) {
          if (!firstTs) firstTs = ts;
          lastTs = ts;
        }
      } catch {
        // skip bad timestamps
      }
    }

    const recType = normalizedType(record);

    // Count messages
    if (recType === "user" || recType === "assistant") {
      messageCount++;
    }

    // Capture first user message text for topic extraction
    if (recType === "user" && firstUserText === null) {
      const txt = topicUserText(record);
      if (txt) firstUserText = txt;
    }

    // Extract token data from assistant messages
    if (recType === "assistant") {
      const msg = record.message as Record<string, unknown> | undefined;
      const usage =
        (msg?.usage as Record<string, unknown>) ??
        (record.usage as Record<string, unknown>);

      if (usage) {
        // Prefer explicit cache fields when present, but tolerate older logs
        // that only expose input/output totals.
        const inp = nonNeg(
          (usage.inputTokens as number) ??
          (usage.input_tokens as number) ??
          0
        );
        const out = nonNeg(
          (usage.outputTokens as number) ??
          (usage.output_tokens as number) ??
          0
        );
        const promptDetails =
          (usage.promptTokensDetails as Record<string, unknown>) ??
          (usage.prompt_tokens_details as Record<string, unknown>) ??
          {};
        const promptCached =
          (promptDetails.cachedTokens as number) ??
          (promptDetails.cached_tokens as number);
        const explicitCacheRead =
          (usage.cacheReadInputTokens as number) ??
          (usage.cache_read_input_tokens as number);
        // Clamp the resolved cache-read. explicitCacheRead / promptCached stay
        // possibly-undefined above on purpose: the inputForCost branch below
        // relies on their `=== undefined` distinction to tell "field present"
        // from "field absent".
        const cacheRead = nonNeg(
          explicitCacheRead ??
          promptCached ??
          0
        );
        const inputForCost =
          explicitCacheRead === undefined && promptCached !== undefined
            ? Math.max(0, inp - cacheRead)
            : inp;
        const cacheCreation =
          (usage.cacheCreation as Record<string, unknown>) ??
          (usage.cache_creation as Record<string, unknown>) ??
          {};
        const cacheWrite1h = nonNeg(
          (cacheCreation.ephemeral_1h_input_tokens as number) ??
          (usage.ephemeral_1h_input_tokens as number) ??
          0
        );
        const cacheWrite5m = nonNeg(
          (cacheCreation.ephemeral_5m_input_tokens as number) ??
          (usage.ephemeral_5m_input_tokens as number) ??
          0
        );
        const cacheWrite = nonNeg(
          (usage.cacheCreationInputTokens as number) ??
          (usage.cache_creation_input_tokens as number) ??
          (cacheWrite1h + cacheWrite5m)
        );

        const modelId =
          (msg?.model as string) ?? (record.model as string) ?? "unknown";
        // SDK and imported transcripts carry only the message id, which repeats
        // across the streamed chunks of one reply the same way a requestId does.
        const reqId =
          (record.requestId as string | undefined) ||
          (msg?.id as string | undefined);
        const key = reqId || `__noreq__${requestUsage.size}`;
        const previous = requestUsage.get(key);
        if (!previous) {
          requestUsage.set(key, {
            input: inputForCost,
            output: out,
            cacheRead,
            cacheWrite,
            cacheWrite1h,
            cacheWrite5m,
            model: modelId, at: typeof record.timestamp === "string" ? record.timestamp : null,
          });
        } else {
          previous.input = Math.max(previous.input, inputForCost);
          previous.output = Math.max(previous.output, out);
          previous.cacheRead = Math.max(previous.cacheRead, cacheRead);
          previous.cacheWrite = Math.max(previous.cacheWrite, cacheWrite);
          previous.cacheWrite1h = Math.max(previous.cacheWrite1h, cacheWrite1h);
          previous.cacheWrite5m = Math.max(previous.cacheWrite5m, cacheWrite5m);
          if (modelId && modelId !== "unknown") previous.model = modelId;
        }
      }

      // Extract tool usage
      const msgContent = msg?.content;
      if (Array.isArray(msgContent)) {
        for (const block of msgContent) {
          if (
            typeof block === "object" &&
            block !== null &&
            (block as Record<string, unknown>).type === "tool_use"
          ) {
            const name = (block as Record<string, unknown>).name;
            if (typeof name === "string") toolsUsed.add(name);
          }
        }
      }
    }
  }

  if (messageCount === 0) return null;

  let priceBasis: string | undefined;
  for (const usage of requestUsage.values()) {
    const normalizedModel = normalizeModelName(usage.model) ?? usage.model;
    const bucket = modelTokenBuckets[usage.model] ??= {input: 0, output: 0, cacheRead: 0, cacheWrite: 0, cacheWrite1h: 0, cacheWrite5m: 0};
    for (const key of ["input", "output", "cacheRead", "cacheWrite", "cacheWrite1h", "cacheWrite5m"] as const) bucket[key] += usage[key];
    totalInput += usage.input; totalOutput += usage.output; totalCacheRead += usage.cacheRead;
    totalCacheWrite += usage.cacheWrite; totalCacheWrite1h += usage.cacheWrite1h; totalCacheWrite5m += usage.cacheWrite5m;
    priceBasis ??= unknownDayBasis(usage.model || normalizedModel, openclawDir, usage.at);
    const current = modelUsage.get(usage.model) ?? 0;
    modelUsage.set(usage.model, current + usage.input + usage.output + usage.cacheRead + usage.cacheWrite);
    const callCost = calculateCost(
      {
        input: usage.input,
        output: usage.output,
        cacheRead: usage.cacheRead,
        cacheWrite: usage.cacheWrite,
      },
      // Raw id, not the family name: calculateCost resolves the generation card
      // (Opus 5.5 is not priced like Opus 5) and falls back to the family.
      usage.model || normalizedModel,
      openclawDir,
      {
        cacheWrite1hTokens: usage.cacheWrite1h,
        cacheWrite5mTokens: usage.cacheWrite5m,
      }, usage.at
    );
    if (callCost > 0) pricedUsageSeen = true;
    exactCostUsd += callCost;
  }

  // Duration
  let durationSeconds = 0;
  if (firstTs && lastTs) {
    durationSeconds = Math.max(
      0,
      (lastTs.getTime() - firstTs.getTime()) / 1000
    );
  }

  // Dominant model
  let dominantModelRaw = "unknown";
  let maxUsage = 0;
  for (const [model, usage] of modelUsage) {
    if (usage > maxUsage) {
      maxUsage = usage;
      dominantModelRaw = model;
    }
  }
  const model = normalizeModelName(dominantModelRaw) ?? dominantModelRaw;

  const tokens: TokenBreakdown = {
    input: totalInput,
    output: totalOutput,
    cacheRead: totalCacheRead,
    cacheWrite: totalCacheWrite,
  };

  // Determine outcome
  let outcome: Outcome = "success";
  if (messageCount <= 2 && totalOutput < 200) {
    outcome = "abandoned";
  } else if (totalOutput < 100 && totalInput > 50_000) {
    outcome = "empty";
  }

  const costUsd = pricedUsageSeen
    ? exactCostUsd
    : calculateCost(tokens, dominantModelRaw || model, openclawDir, {
        cacheWrite1hTokens: totalCacheWrite1h,
        cacheWrite5mTokens: totalCacheWrite5m,
      }, firstTs);

  const topic = firstUserText ? extractTopic(firstUserText) : undefined;

  return {
    system: "openclaw",
    sessionId,
    agentName,
    project: agentName, // OpenClaw scopes by agent, not project
    timestamp: firstTs ?? new Date(),
    durationSeconds,
    tokens,
    costUsd,
    model,
    rawModel: dominantModelRaw,
    modelTokenBuckets,
    runType: "manual",
    outcome,
    messageCount,
    toolsUsed: Array.from(toolsUsed).sort(),
    sourcePath,
    cacheWrite1hTokens: totalCacheWrite1h,
    cacheWrite5mTokens: totalCacheWrite5m, ...(priceBasis ? { priceBasis } : {}),
    ...(topic ? { topic } : {}),
  };
}

/**
 * Load session-level token aggregates from sessions.json.
 * OpenClaw stores authoritative totals here (inputTokens, outputTokens, contextTokens).
 * Returns a map of sessionId -> { inputTokens, outputTokens, contextTokens }.
 */
function loadSessionIndex(
  openclawDir: string,
  agentName: string
): Map<string, { inputTokens: number; outputTokens: number; contextTokens: number }> {
  const result = new Map<string, { inputTokens: number; outputTokens: number; contextTokens: number }>();
  const indexPath = path.join(openclawDir, "agents", agentName, "sessions", "sessions.json");

  try {
    if (!fs.existsSync(indexPath)) return result;
    const stat = fs.statSync(indexPath);
    if (stat.size > 10_000_000) return result; // Skip huge index files
    const data = JSON.parse(fs.readFileSync(indexPath, "utf-8"));

    // sessions.json can be an array or object of session entries
    const entries = Array.isArray(data) ? data : Object.values(data);
    for (const entry of entries) {
      if (typeof entry !== "object" || entry === null) continue;
      const e = entry as Record<string, unknown>;
      const id = e.id as string ?? e.sessionId as string;
      if (!id) continue;
      result.set(id, {
        inputTokens: Number(e.inputTokens) || 0,
        outputTokens: Number(e.outputTokens) || 0,
        contextTokens: Number(e.contextTokens) || 0,
      });
    }
  } catch {
    // sessions.json not available or malformed
  }

  return result;
}

/**
 * Scan all agents and sessions within the given day window.
 *
 * Returns all parsed AgentRuns sorted by timestamp (newest first).
 */
export function scanAllSessions(
  openclawDir: string,
  days: number = 30
): AgentRun[] {
  const agents = listAgents(openclawDir);
  const agentDbs = findAgentSqliteDatabases(openclawDir);
  const allRuns: AgentRun[] = [];

  for (const agent of agents) {
    const sessionIndex = loadSessionIndex(openclawDir, agent);
    const sources = findSessionSources(openclawDir, agent, days, agentDbs);
    for (const { source, agentName, sessionId } of sources) {
      const run = parseSessionSource(source, agentName, openclawDir);
      if (!run) continue;

      // If transcript parsing yielded zero tokens, fall back to sessions.json
      if (run.tokens.input === 0 && run.tokens.output === 0) {
        const indexed = sessionIndex.get(sessionId);
        if (indexed) {
          run.tokens.input = indexed.inputTokens;
          run.tokens.output = indexed.outputTokens;
          run.costUsd = calculateCost(run.tokens, run.model, openclawDir, {
            cacheWrite1hTokens: run.cacheWrite1hTokens ?? 0,
            cacheWrite5mTokens: run.cacheWrite5mTokens ?? 0,
          }, run.timestamp);
        }
      }

      allRuns.push(run);
    }
  }

  allRuns.sort(
    (a, b) => b.timestamp.getTime() - a.timestamp.getTime()
  );
  return allRuns;
}

/**
 * Parse a single OpenClaw session JSONL file into a per-turn breakdown.
 *
 * Each TurnData represents one user→assistant exchange. User messages are
 * paired with the immediately following assistant response. Turns without
 * an assistant response (e.g. trailing user messages) are included with
 * zero token counts.
 *
 * Returns TurnData[] sorted by timestamp ascending.
 * Malformed JSONL lines are silently skipped.
 */
export function parseSessionTurns(
  filePath: string,
  openclawDir?: string
): TurnData[] {
  const lines = readLinesFromRef(filePath);
  if (!lines) return [];
  return parseSessionTurnsFromLines(lines, openclawDir);
}

/**
 * Parse per-turn data from already-split JSONL lines.
 *
 * Split out from {@link parseSessionTurns} so callers that have already read the
 * file (e.g. {@link extractCostlyPrompts}) can reuse the same lines instead of
 * reading and splitting the same file a second time.
 *
 * Multi-provider token field handling:
 * - Claude (Anthropic): cache_read_input_tokens / cache_creation_input_tokens
 * - GPT-5 / OpenAI: cached_tokens inside usage.prompt_tokens_details
 * - Gemini / others: no cache fields, input/output only
 */
function parseSessionTurnsFromLines(
  lines: string[],
  openclawDir?: string
): TurnData[] {
  // Collect all parsed records in order
  interface RawRecord {
    type: string;
    timestamp: string | null;
    record: Record<string, unknown>;
  }

  const records: RawRecord[] = [];
  for (const line of lines) {
    const record = parseLine(line);
    if (!record) continue;

    const recType = normalizedType(record);
    if (recType !== "user" && recType !== "assistant") continue;

    // Skip sidechain messages (internal tool orchestration, not real user prompts)
    // Must match the same filter in extractCostlyPrompts to keep turn indexes aligned.
    if (recType === "user" && record.isSidechain === true) continue;

    const tsRaw = record.timestamp as string | undefined;
    let timestamp: string | null = null;
    if (tsRaw) {
      try {
        const ts = new Date(tsRaw);
        if (!isNaN(ts.getTime())) timestamp = ts.toISOString();
      } catch {
        // keep null
      }
    }

    records.push({ type: recType, timestamp, record });
  }

  const turns: TurnData[] = [];
  let turnIndex = 0;

  for (let i = 0; i < records.length; i++) {
    const current = records[i];

    // Only start a turn on a user message
    if (current.type !== "user") continue;

    // Look ahead for the next assistant message
    const nextAssistant = records[i + 1]?.type === "assistant"
      ? records[i + 1]
      : null;

    if (!nextAssistant) {
      // Trailing user message with no response yet — emit minimal turn
      turns.push({
        turnIndex: turnIndex++,
        role: "user",
        inputTokens: 0,
        outputTokens: 0,
        cacheRead: 0,
        cacheCreation: 0,
        model: "unknown",
        timestamp: current.timestamp,
        toolsUsed: [],
        costUsd: 0,
      });
      continue;
    }

    // Skip past the assistant message we're consuming
    i++;

    const assistantRecord = nextAssistant.record;
    const msg = assistantRecord.message as Record<string, unknown> | undefined;
    const usageRaw =
      (msg?.usage as Record<string, unknown>) ??
      (assistantRecord.usage as Record<string, unknown>) ??
      {};

    // --- Input tokens ---
    const inputTokens = nonNeg(
      (usageRaw.inputTokens as number) ??
      (usageRaw.input_tokens as number) ??
      0
    );

    // --- Output tokens ---
    const outputTokens = nonNeg(
      (usageRaw.outputTokens as number) ??
      (usageRaw.output_tokens as number) ??
      0
    );

    // --- Cache read ---
    // Claude: cache_read_input_tokens
    // OpenAI: usage.prompt_tokens_details.cached_tokens
    const promptDetails =
      (usageRaw.promptTokensDetails as Record<string, unknown>) ??
      (usageRaw.prompt_tokens_details as Record<string, unknown>) ?? {};
    const promptCached =
      (promptDetails.cachedTokens as number) ??
      (promptDetails.cached_tokens as number);
    const explicitCacheRead =
      (usageRaw.cacheReadInputTokens as number) ??
      (usageRaw.cache_read_input_tokens as number);
    // Clamp the resolved cache-read; explicitCacheRead / promptCached stay
    // possibly-undefined above so the freshInputTokens branch can still tell
    // "field present" from "field absent".
    const cacheRead = nonNeg(
      explicitCacheRead ??
      promptCached ??
      0
    );
    const freshInputTokens =
      explicitCacheRead === undefined && promptCached !== undefined
        ? Math.max(0, inputTokens - cacheRead)
        : inputTokens;

    // --- Cache creation (write) ---
    // Claude: cache_creation_input_tokens or ephemeral buckets
    const cacheCreationObj =
      (usageRaw.cacheCreation as Record<string, unknown>) ??
      (usageRaw.cache_creation as Record<string, unknown>) ??
      {};
    const cacheWrite1h = nonNeg(
      (cacheCreationObj.ephemeral_1h_input_tokens as number) ??
      (usageRaw.ephemeral_1h_input_tokens as number) ??
      0
    );
    const cacheWrite5m = nonNeg(
      (cacheCreationObj.ephemeral_5m_input_tokens as number) ??
      (usageRaw.ephemeral_5m_input_tokens as number) ??
      0
    );
    const cacheCreation = nonNeg(
      (usageRaw.cacheCreationInputTokens as number) ??
      (usageRaw.cache_creation_input_tokens as number) ??
      (cacheWrite1h + cacheWrite5m)
    );

    // --- Model ---
    const modelRaw =
      (msg?.model as string) ?? (assistantRecord.model as string) ?? "unknown";
    const model = normalizeModelName(modelRaw) ?? modelRaw;

    // --- Tools used ---
    const toolsUsed: string[] = [];
    const msgContent = msg?.content;
    if (Array.isArray(msgContent)) {
      for (const block of msgContent) {
        if (
          typeof block === "object" &&
          block !== null &&
          (block as Record<string, unknown>).type === "tool_use"
        ) {
          const name = (block as Record<string, unknown>).name;
          if (typeof name === "string" && !toolsUsed.includes(name)) {
            toolsUsed.push(name);
          }
        }
      }
    }

    // --- Cost ---
    const tokens: TokenBreakdown = {
      input: freshInputTokens,
      output: outputTokens,
      cacheRead,
      cacheWrite: cacheCreation,
    };
    const costUsd = calculateCost(tokens, modelRaw || model, openclawDir, {
      cacheWrite1hTokens: cacheWrite1h,
      cacheWrite5mTokens: cacheWrite5m,
    }, nextAssistant.timestamp ?? current.timestamp);

    turns.push({
      turnIndex: turnIndex++,
      role: "assistant",
      inputTokens,
      outputTokens,
      cacheRead,
      cacheCreation,
      model,
      timestamp: nextAssistant.timestamp ?? current.timestamp,
      toolsUsed: toolsUsed.sort(),
      costUsd,
    });
  }

  // Sort by timestamp ascending; nulls go last
  turns.sort((a, b) => {
    if (!a.timestamp && !b.timestamp) return a.turnIndex - b.turnIndex;
    if (!a.timestamp) return 1;
    if (!b.timestamp) return -1;
    return a.timestamp < b.timestamp ? -1 : a.timestamp > b.timestamp ? 1 : 0;
  });

  return turns;
}

/**
 * Extract the costliest user prompts from a single session JSONL file.
 *
 * Each entry pairs the user message text with the token/cost data from the
 * immediately following assistant response, mirroring Python's
 * `_extract_costly_prompts()`. Text is truncated to 120 characters.
 *
 * Sidechain messages and tool-result-only turns are skipped, matching the
 * Python implementation's filtering logic.
 *
 * @param filePath   Path to a `.jsonl` session file.
 * @param topN       Number of costliest prompts to return (default 5).
 * @param openclawDir  Optional OpenClaw data root for pricing config.
 * @returns CostlyPrompt[] sorted by costUsd descending, length <= topN.
 */
export function extractCostlyPrompts(
  filePath: string,
  topN: number = 5,
  openclawDir?: string
): CostlyPrompt[] {
  // Read the file once, then derive both the per-turn token/cost data and the
  // user message text from the same lines. (This previously read the file twice:
  // once inside parseSessionTurns and once here to walk for user text. Reusing the
  // lines also makes the turn-index pairing immune to the file changing between
  // two separate reads.)
  const lines = readLinesFromRef(filePath);
  if (!lines) return [];

  // Get per-turn token/cost data, walking in document order so we can pair each
  // user message with the matching turn by turnIndex.
  const turns = parseSessionTurnsFromLines(lines, openclawDir);
  if (turns.length === 0) return [];

  // Build a turn iterator (turns are sorted ascending by timestamp/turnIndex)
  // We walk records in document order and pair user text with the next assistant turn.
  const turnsByIndex = new Map<number, TurnData>();
  for (const t of turns) {
    turnsByIndex.set(t.turnIndex, t);
  }

  // Walk document order: when we hit a user record, capture text;
  // when we hit the following assistant record, emit a CostlyPrompt entry.
  interface PendingPrompt {
    text: string;
    timestamp: string | null;
  }

  let pendingPrompt: PendingPrompt | null = null;
  let turnIndexCounter = 0;
  const results: CostlyPrompt[] = [];

  for (const line of lines) {
    const record = parseLine(line);
    if (!record) continue;

    const recType = normalizedType(record);

    if (recType === "user") {
      // Skip sidechain messages (internal tool orchestration, not real user prompts)
      if (record.isSidechain === true) continue;

      const msg = record.message as Record<string, unknown> | undefined;
      const rawContent = (msg?.content ?? record.content) as unknown;

      // Extract text from the user message content
      let text = "";
      if (typeof rawContent === "string") {
        text = rawContent;
      } else if (Array.isArray(rawContent)) {
        const blocks = rawContent as Array<Record<string, unknown>>;
        // Skip if all items are tool_result blocks (not a real user prompt)
        const types = blocks
          .filter((b) => typeof b === "object" && b !== null)
          .map((b) => b.type as string);
        if (types.length > 0 && types.every((t) => t === "tool_result")) {
          continue;
        }
        // Find the first text block
        for (const block of blocks) {
          if (typeof block === "object" && block !== null) {
            if ((block.type as string) === "text" && typeof block.text === "string") {
              text = block.text;
              break;
            }
          } else if (typeof block === "string") {
            text = block;
            break;
          }
        }
      }

      // Only track prompts with meaningful content (>5 chars, matching Python)
      if (text.length > 5) {
        const tsRaw = record.timestamp as string | undefined;
        let timestamp: string | null = null;
        if (tsRaw) {
          try {
            const ts = new Date(tsRaw);
            if (!isNaN(ts.getTime())) timestamp = ts.toISOString();
          } catch {
            // keep null
          }
        }
        pendingPrompt = { text: text.slice(0, 120), timestamp };
      }
    } else if (recType === "assistant" && pendingPrompt !== null) {
      // Find the matching turn by its position in the turn sequence
      const turn = turnsByIndex.get(turnIndexCounter);
      turnIndexCounter++;

      if (turn && turn.costUsd >= 0) {
        const freshInput = Math.max(0, turn.inputTokens - turn.cacheRead);
        results.push({
          text: pendingPrompt.text,
          tokensIn: turn.inputTokens,
          tokensOut: turn.outputTokens,
          cacheRead: turn.cacheRead,
          cacheWrite: turn.cacheCreation,
          freshInput,
          costUsd: Math.round(turn.costUsd * 10000) / 10000,
          model: turn.model,
          timestamp: turn.timestamp ?? pendingPrompt.timestamp,
        });
      }
      pendingPrompt = null;
    }
  }

  results.sort((a, b) => b.costUsd - a.costUsd);
  return results.slice(0, topN);
}

/**
 * Classify runs as heartbeat/cron based on OpenClaw cron config.
 *
 * Reads ~/.openclaw/cron/ for heartbeat configurations and marks
 * matching agent runs accordingly.
 */
export function classifyCronRuns(
  openclawDir: string,
  runs: AgentRun[]
): void {
  const cronDir = path.join(openclawDir, "cron");
  if (!fs.existsSync(cronDir)) return;

  // Read cron config to identify heartbeat agents
  const cronAgents: Set<string> = new Set();
  try {
    const configPath = path.join(openclawDir, "config.json");
    if (fs.existsSync(configPath)) {
      const config = JSON.parse(fs.readFileSync(configPath, "utf-8"));
      const crons = config.cron ?? config.heartbeat ?? {};
      for (const key of Object.keys(crons)) {
        if (key === "__proto__" || key === "constructor" || key === "prototype") continue;
        cronAgents.add(key);
      }
    }
  } catch {
    // No cron config, skip
  }

  // Also check cron directory for agent-named configs
  try {
    const cronFiles = fs.readdirSync(cronDir);
    for (const file of cronFiles) {
      if (file.endsWith(".json") || file.endsWith(".yaml")) {
        cronAgents.add(path.basename(file, path.extname(file)));
      }
    }
  } catch {
    // skip
  }

  // Mark matching runs
  for (const run of runs) {
    if (cronAgents.has(run.agentName)) {
      (run as { runType: string }).runType = "heartbeat";
    }
  }
}
