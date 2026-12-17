import { AgentRun } from "./models";
/**
 * Where one session's transcript lives. JSONL sources are whole files; SQLite
 * sources address one session's rows inside a per-agent database.
 */
export type SessionSource = {
    kind: "jsonl";
    filePath: string;
    sessionId: string;
} | {
    kind: "sqlite";
    dbPath: string;
    sessionId: string;
};
/**
 * Locate every per-agent transcript database on this install: first via the
 * OpenClaw 2026.12.x registry (state/openclaw.sqlite -> agent_databases), then
 * by filesystem discovery so an install with a missing registry row still
 * scans. Databases that no longer exist on disk are skipped.
 */
export declare function findAgentSqliteDatabases(openclawDir: string): Array<{
    agentName: string;
    dbPath: string;
}>;
/**
 * Sessions with activity inside the given day window, newest first. Recency
 * comes from session_windows.updated_at when that table exists, otherwise
 * from the newest transcript_events row per session.
 */
export declare function findSqliteSessions(dbPath: string, days?: number): Array<{
    sessionId: string;
    mtime: number;
}>;
/** True when the agent database holds any transcript rows for this session. */
export declare function sqliteSessionExists(dbPath: string, sessionId: string): boolean;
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
export declare function readSqliteSessionLines(dbPath: string, sessionId: string): string[] | null;
/** Stable string form of a SessionSource, used as AgentRun.sourcePath. */
export declare function sessionRefFromSource(source: SessionSource): string;
/** Inverse of sessionRefFromSource; plain paths map to a JSONL source. */
export declare function sessionSourceFromRef(ref: string): SessionSource | null;
/** Read a session's lines from either storage generation. */
export declare function readSessionLines(source: SessionSource): string[] | null;
/** readSessionLines for callers holding a path or a sqlite:// ref. */
export declare function readLinesFromRef(ref: string): string[] | null;
/**
 * Every session of one agent inside the day window, from both storage
 * generations. A session present in both (e.g. mid-migration) parses once,
 * from JSONL.
 */
export declare function findSessionSources(openclawDir: string, agentName: string, days?: number, agentDbs?: Array<{
    agentName: string;
    dbPath: string;
}>): Array<{
    source: SessionSource;
    agentName: string;
    sessionId: string;
    mtime: number;
}>;
/**
 * Parse a single OpenClaw session from either storage generation into an
 * AgentRun. sourcePath in the result is the source's stable ref form (the
 * file path for JSONL, a sqlite:// URI for database rows).
 */
export declare function parseSessionSource(source: SessionSource, agentName: string, openclawDir?: string): AgentRun | null;
/**
 * Resolve where a live session's transcript is stored: its legacy JSONL file
 * when present, otherwise the SQLite generation (OpenClaw 2026.12.x+), where
 * the session lives in its agent's per-agent database.
 */
export declare function resolveSessionSource(openclawDir: string, agentId: string | undefined, sessionId: string): SessionSource | null;
//# sourceMappingURL=session-sources.d.ts.map