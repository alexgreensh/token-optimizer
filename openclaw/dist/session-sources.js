"use strict";
var __createBinding = (this && this.__createBinding) || (Object.create ? (function(o, m, k, k2) {
    if (k2 === undefined) k2 = k;
    var desc = Object.getOwnPropertyDescriptor(m, k);
    if (!desc || ("get" in desc ? !m.__esModule : desc.writable || desc.configurable)) {
      desc = { enumerable: true, get: function() { return m[k]; } };
    }
    Object.defineProperty(o, k2, desc);
}) : (function(o, m, k, k2) {
    if (k2 === undefined) k2 = k;
    o[k2] = m[k];
}));
var __setModuleDefault = (this && this.__setModuleDefault) || (Object.create ? (function(o, v) {
    Object.defineProperty(o, "default", { enumerable: true, value: v });
}) : function(o, v) {
    o["default"] = v;
});
var __importStar = (this && this.__importStar) || (function () {
    var ownKeys = function(o) {
        ownKeys = Object.getOwnPropertyNames || function (o) {
            var ar = [];
            for (var k in o) if (Object.prototype.hasOwnProperty.call(o, k)) ar[ar.length] = k;
            return ar;
        };
        return ownKeys(o);
    };
    return function (mod) {
        if (mod && mod.__esModule) return mod;
        var result = {};
        if (mod != null) for (var k = ownKeys(mod), i = 0; i < k.length; i++) if (k[i] !== "default") __createBinding(result, mod, k[i]);
        __setModuleDefault(result, mod);
        return result;
    };
})();
Object.defineProperty(exports, "__esModule", { value: true });
exports.findAgentSqliteDatabases = findAgentSqliteDatabases;
exports.findSqliteSessions = findSqliteSessions;
exports.sqliteSessionExists = sqliteSessionExists;
exports.readSqliteSessionLines = readSqliteSessionLines;
exports.sessionRefFromSource = sessionRefFromSource;
exports.sessionSourceFromRef = sessionSourceFromRef;
exports.readSessionLines = readSessionLines;
exports.readLinesFromRef = readLinesFromRef;
exports.findSessionSources = findSessionSources;
exports.parseSessionSource = parseSessionSource;
exports.resolveSessionSource = resolveSessionSource;
/**
 * OpenClaw session source resolution.
 *
 * A SessionSource says where one session's transcript lives and how to read
 * it as JSONL lines, across OpenClaw's two storage generations: legacy JSONL
 * files, and the SQLite generation (OpenClaw 2026.12.x+, issue #384) where
 * transcripts live in per-agent databases registered in state/openclaw.sqlite.
 * The SQLite migration copies JSONL lines into transcript_events verbatim, so
 * both sources feed the single parse path in session-parser.ts.
 */
const fs = __importStar(require("fs"));
const path = __importStar(require("path"));
const session_parser_1 = require("./session-parser");
let sqliteModule;
/**
 * node:sqlite is built in on node >= 22.5 (flagged on early 22.x, unflagged
 * from 22.13 / 23.4). On runtimes without it the parser stays JSONL-only
 * instead of failing the whole scan.
 */
function loadSqlite() {
    if (sqliteModule !== undefined)
        return sqliteModule;
    try {
        sqliteModule = require("node:sqlite");
    }
    catch {
        sqliteModule = null;
    }
    return sqliteModule;
}
function openReadOnlyDb(dbPath) {
    const sqlite = loadSqlite();
    if (!sqlite)
        return null;
    try {
        // A short busy timeout: OpenClaw may hold a write lock (rollback-journal
        // databases block readers during a commit). Wait briefly rather than fail
        // the read on the first SQLITE_BUSY; runtimes without the option ignore it.
        return new sqlite.DatabaseSync(dbPath, { readOnly: true, timeout: SQLITE_BUSY_TIMEOUT_MS });
    }
    catch {
        return null;
    }
}
function tableExists(db, name) {
    try {
        return (db.prepare("SELECT name FROM sqlite_master WHERE type = 'table' AND name = ?").all(name)
            .length > 0);
    }
    catch {
        return false;
    }
}
function tableColumns(db, name) {
    const cols = new Set();
    try {
        // PRAGMA does not accept bound parameters; the name is an internal constant.
        for (const row of db.prepare(`PRAGMA table_info(${JSON.stringify(name)})`).all()) {
            const n = row.name;
            if (typeof n === "string")
                cols.add(n);
        }
    }
    catch {
        /* ignore */
    }
    return cols;
}
/** Tolerate both millisecond and second epoch stamps. */
function epochMs(v) {
    const n = Number(v);
    if (!Number.isFinite(n) || n <= 0)
        return 0;
    return n < 1e12 ? n * 1000 : n;
}
const SQLITE_BUSY_TIMEOUT_MS = 250;
/** Sentinel: a compressed row would decode past the remaining size budget. */
const OVER_BUDGET = Symbol("over-budget");
function zstdDecompressToString(buf, maxBytes) {
    let fn;
    try {
        const zlib = require("node:zlib");
        fn = zlib.zstdDecompressSync;
    }
    catch {
        return null;
    }
    if (typeof fn !== "function")
        return null;
    try {
        // Bound the decoded size so one compressed row cannot balloon in memory.
        return Buffer.from(fn(buf, { maxOutputLength: Math.max(1, maxBytes + 1) })).toString("utf-8");
    }
    catch (err) {
        const code = err?.code;
        return code === "ERR_BUFFER_TOO_LARGE" || err instanceof RangeError ? OVER_BUDGET : null;
    }
}
/**
 * Locate every per-agent transcript database on this install: first via the
 * OpenClaw 2026.12.x registry (state/openclaw.sqlite -> agent_databases), then
 * by filesystem discovery so an install with a missing registry row still
 * scans. Databases that no longer exist on disk are skipped.
 */
function findAgentSqliteDatabases(openclawDir) {
    const results = [];
    const seen = new Set();
    const add = (agentName, dbPath) => {
        if (!agentName || !dbPath)
            return;
        const resolved = path.resolve(dbPath);
        if (seen.has(resolved))
            return;
        if (!fs.existsSync(resolved))
            return;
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
                        const r = row;
                        add(String(r.agent_id ?? ""), String(r.path ?? ""));
                    }
                }
            }
        }
        catch {
            /* registry unreadable: fall through to filesystem discovery */
        }
        finally {
            try {
                registry.close();
            }
            catch {
                /* ignore */
            }
        }
    }
    try {
        const agentsDir = path.join(openclawDir, "agents");
        for (const agent of (0, session_parser_1.listAgents)(openclawDir)) {
            add(agent, path.join(agentsDir, agent, "agent", "openclaw-agent.sqlite"));
        }
    }
    catch {
        /* ignore */
    }
    return results;
}
/**
 * Sessions with activity inside the given day window, newest first. Recency
 * comes from session_windows.updated_at when that table exists, otherwise
 * from the newest transcript_events row per session.
 */
function findSqliteSessions(dbPath, days = 30) {
    const cutoff = Date.now() - days * 86400 * 1000;
    const out = [];
    const db = openReadOnlyDb(dbPath);
    if (!db)
        return out;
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
                    const r = row;
                    const sessionId = String(r.session_id ?? "");
                    const mtime = epochMs(r.updated_at);
                    if (sessionId && mtime >= cutoff)
                        out.push({ sessionId, mtime });
                }
            }
        }
        if (!windowsUsable && tableExists(db, "transcript_events")) {
            for (const row of db
                .prepare("SELECT session_id, MAX(created_at) AS last FROM transcript_events GROUP BY session_id")
                .all()) {
                const r = row;
                const sessionId = String(r.session_id ?? "");
                const mtime = epochMs(r.last);
                if (sessionId && mtime >= cutoff)
                    out.push({ sessionId, mtime });
            }
        }
    }
    catch {
        /* partial read: return what resolved */
    }
    finally {
        try {
            db.close();
        }
        catch {
            /* ignore */
        }
    }
    out.sort((a, b) => b.mtime - a.mtime);
    return out;
}
/** True when the agent database holds any transcript rows for this session. */
function sqliteSessionExists(dbPath, sessionId) {
    const db = openReadOnlyDb(dbPath);
    if (!db)
        return false;
    try {
        if (tableExists(db, "session_windows")) {
            const rows = db
                .prepare("SELECT session_id FROM session_windows WHERE session_id = ? LIMIT 1")
                .all(sessionId);
            if (rows.length > 0)
                return true;
        }
        if (tableExists(db, "transcript_events")) {
            return (db.prepare("SELECT seq FROM transcript_events WHERE session_id = ? LIMIT 1").all(sessionId)
                .length > 0);
        }
        return false;
    }
    catch {
        return false;
    }
    finally {
        try {
            db.close();
        }
        catch {
            /* ignore */
        }
    }
}
const SESSION_MAX_BYTES = 50 * 1024 * 1024; // OOM guard for one session, JSONL or SQLite
/**
 * Read one session's transcript rows from the agent database as JSONL-line
 * strings, in seq order. event_json rows pass through verbatim (the SQLite
 * migration copied the JSONL lines unchanged); event_zstd rows decompress
 * through zlib.
 *
 * Same contract as the JSONL reader: a session over 50 MB (counted in bytes,
 * as a JSONL file is), or one that cannot be read to the end, returns null
 * (skipped), never a partial session that would under-report its tokens. A
 * compressed row this runtime cannot decode (no zstd, or a corrupt blob)
 * makes the whole session unreadable for the same reason. The stored size is
 * summed in SQLite before any row is loaded, so one huge row cannot balloon
 * memory either; rows then stream one at a time.
 */
function readSqliteSessionLines(dbPath, sessionId) {
    const db = openReadOnlyDb(dbPath);
    if (!db)
        return null;
    const lines = [];
    try {
        if (!tableExists(db, "transcript_events"))
            return null;
        const cols = tableColumns(db, "transcript_events");
        if (!cols.has("session_id") || !cols.has("seq"))
            return null;
        const hasJson = cols.has("event_json");
        const hasZstd = cols.has("event_zstd");
        if (!hasJson && !hasZstd)
            return null;
        const select = `SELECT seq, ${hasJson ? "event_json" : "NULL AS event_json"}, ${hasZstd ? "event_zstd" : "NULL AS event_zstd"} FROM transcript_events WHERE session_id = ? ORDER BY seq`;
        // octet_length reads the stored size without loading the value (SQLite
        // 3.43+); on an older SQLite the streaming check below still applies.
        let stored;
        try {
            stored = db
                .prepare(`SELECT COALESCE(SUM(${hasJson ? "octet_length(event_json)" : "0"}), 0)` +
                ` + COALESCE(SUM(${hasZstd ? "octet_length(event_zstd)" : "0"}), 0) AS n` +
                " FROM transcript_events WHERE session_id = ?")
                .all(sessionId)[0];
        }
        catch {
            stored = undefined;
        }
        if (Number(stored?.n ?? 0) > SESSION_MAX_BYTES)
            return null;
        let total = 0;
        const stmt = db.prepare(select);
        const rows = typeof stmt.iterate === "function" ? stmt.iterate(sessionId) : stmt.all(sessionId);
        for (const row of rows) {
            const r = row;
            let line = null;
            if (typeof r.event_json === "string")
                line = r.event_json;
            else if (r.event_zstd != null && r.event_zstd.length > 0) {
                const decoded = zstdDecompressToString(r.event_zstd, SESSION_MAX_BYTES - total);
                if (decoded === OVER_BUDGET || decoded === null)
                    return null;
                line = decoded;
            }
            if (line === null)
                continue;
            total += Buffer.byteLength(line, "utf-8");
            if (total > SESSION_MAX_BYTES)
                return null; // skipped, as the JSONL reader skips
            lines.push(line);
        }
    }
    catch {
        return null; // a failed read (locked, corrupt) is not an empty session
    }
    finally {
        try {
            db.close();
        }
        catch {
            /* ignore */
        }
    }
    return lines;
}
/** Stable string form of a SessionSource, used as AgentRun.sourcePath. */
function sessionRefFromSource(source) {
    return source.kind === "jsonl"
        ? source.filePath
        : `${SQLITE_REF_PREFIX}${encodeURIComponent(source.dbPath)}#${encodeURIComponent(source.sessionId)}`;
}
const SQLITE_REF_PREFIX = "sqlite://";
/** Inverse of sessionRefFromSource; plain paths map to a JSONL source. */
function sessionSourceFromRef(ref) {
    if (!ref.startsWith(SQLITE_REF_PREFIX)) {
        return { kind: "jsonl", filePath: ref, sessionId: path.basename(ref, ".jsonl") };
    }
    const hash = ref.indexOf("#");
    if (hash < 0)
        return null;
    const dbPath = decodeURIComponent(ref.slice(SQLITE_REF_PREFIX.length, hash));
    const sessionId = decodeURIComponent(ref.slice(hash + 1));
    if (!dbPath || !sessionId)
        return null;
    return { kind: "sqlite", dbPath, sessionId };
}
/** Read a session's lines from either storage generation. */
function readSessionLines(source) {
    if (source.kind === "sqlite")
        return readSqliteSessionLines(source.dbPath, source.sessionId);
    try {
        const stat = fs.statSync(source.filePath);
        if (stat.size > SESSION_MAX_BYTES)
            return null; // Skip files >50MB to prevent OOM
        return fs.readFileSync(source.filePath, "utf-8").split("\n");
    }
    catch {
        return null;
    }
}
/** readSessionLines for callers holding a path or a sqlite:// ref. */
function readLinesFromRef(ref) {
    const source = sessionSourceFromRef(ref);
    return source ? readSessionLines(source) : null;
}
/**
 * Every session of one agent inside the day window, from both storage
 * generations. A session present in both (e.g. mid-migration) parses once,
 * from JSONL.
 */
function findSessionSources(openclawDir, agentName, days = 30, agentDbs) {
    const results = [];
    const seen = new Set();
    for (const f of (0, session_parser_1.findSessionFiles)(openclawDir, agentName, days)) {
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
        if (dbAgent !== agentName)
            continue;
        for (const { sessionId, mtime } of findSqliteSessions(dbPath, days)) {
            if (seen.has(sessionId))
                continue;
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
 * Parse a single OpenClaw session from either storage generation into an
 * AgentRun. sourcePath in the result is the source's stable ref form (the
 * file path for JSONL, a sqlite:// URI for database rows).
 */
function parseSessionSource(source, agentName, openclawDir) {
    const lines = readSessionLines(source);
    if (!lines)
        return null;
    return (0, session_parser_1.parseSessionLines)(lines, source.sessionId, sessionRefFromSource(source), agentName, openclawDir);
}
/**
 * Resolve where a live session's transcript is stored: its legacy JSONL file
 * when present, otherwise the SQLite generation (OpenClaw 2026.12.x+), where
 * the session lives in its agent's per-agent database.
 */
function resolveSessionSource(openclawDir, agentId, sessionId) {
    if (agentId) {
        const direct = path.join(openclawDir, "agents", agentId, "sessions", `${sessionId}.jsonl`);
        if (fs.existsSync(direct))
            return { kind: "jsonl", filePath: direct, sessionId };
    }
    const agentsDir = path.join(openclawDir, "agents");
    let entries;
    try {
        entries = fs.readdirSync(agentsDir, { withFileTypes: true });
    }
    catch {
        entries = [];
    }
    for (const entry of entries) {
        if (!entry.isDirectory())
            continue;
        const candidate = path.join(agentsDir, entry.name, "sessions", `${sessionId}.jsonl`);
        if (fs.existsSync(candidate))
            return { kind: "jsonl", filePath: candidate, sessionId };
    }
    for (const { agentName, dbPath } of findAgentSqliteDatabases(openclawDir)) {
        if (agentId && agentName !== agentId)
            continue;
        if (sqliteSessionExists(dbPath, sessionId))
            return { kind: "sqlite", dbPath, sessionId };
    }
    return null;
}
//# sourceMappingURL=session-sources.js.map