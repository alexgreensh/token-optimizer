export interface TokenBreakdown {
    input: number;
    output: number;
    cacheRead: number;
    cacheWrite: number;
}
export declare function totalTokens(t: TokenBreakdown): number;
/**
 * Billable token basis = fresh_input + cache_create + output, EXCLUDING
 * cache_read. Mirrors measure.py's `model_usage` (line 9019: `billable = u["inp"]
 * + u["cc"] + u["out"]`), which is the canonical SPENT / model_mix basis.
 * cache_read is a discounted reuse class, not a fresh billable unit, so it is
 * excluded from the "what you spent" total to match the HTML dashboards.
 */
export declare function billableTokens(t: TokenBreakdown): number;
export type RunType = "manual" | "heartbeat" | "cron";
export type Outcome = "success" | "failure" | "empty" | "abandoned";
export type Severity = "low" | "medium" | "high" | "critical";
/** How full the context is now. tokens.input is a sum over all requests, so it only stands in when nothing better is known. */
export declare function contextTokens(run: Pick<AgentRun, "tokens" | "lastPromptTokens">): number;
export interface AgentRun {
    system: "openclaw";
    sessionId: string;
    agentName: string;
    project: string;
    timestamp: Date;
    durationSeconds: number;
    tokens: TokenBreakdown;
    /** Prompt size of the last request, known where usage has OpenClaw's own names. */
    lastPromptTokens?: number;
    costUsd: number;
    model: string;
    rawModel?: string;
    modelTokenBuckets?: Record<string, TokenBreakdown & {
        cacheWrite1h: number;
        cacheWrite5m: number;
    }>;
    runType: RunType;
    outcome: Outcome;
    messageCount: number;
    toolsUsed: string[];
    sourcePath: string;
    cacheWrite1hTokens?: number;
    cacheWrite5mTokens?: number;
    errorMessage?: string;
    /** First user message topic, extracted and truncated to 120 chars. */
    topic?: string;
    /** Set when a request on a dated card named no usable day and took the cheaper card. */
    priceBasis?: string;
}
export interface WasteFinding {
    system: "openclaw";
    agentName: string;
    wasteType: string;
    tier: number;
    severity: Severity;
    confidence: number;
    description: string;
    monthlyWasteUsd: number;
    monthlyWasteTokens: number;
    recommendation: string;
    fixSnippet: string;
    evidence: Record<string, unknown>;
}
export interface TurnData {
    turnIndex: number;
    role: string;
    inputTokens: number;
    outputTokens: number;
    cacheRead: number;
    cacheCreation: number;
    model: string;
    timestamp: string | null;
    toolsUsed: string[];
    costUsd: number;
}
export interface CostlyPrompt {
    /** User prompt text, truncated to 120 characters. */
    text: string;
    /** Total input tokens billed for the subsequent assistant turn (fresh + cache_read + cache_write). */
    tokensIn: number;
    /** Output tokens for the subsequent assistant turn. */
    tokensOut: number;
    /** Cache-read tokens consumed by this turn. */
    cacheRead: number;
    /** Cache-write tokens created by this turn. */
    cacheWrite: number;
    /** Fresh (non-cached) input tokens, excluding cache reads and writes. */
    freshInput: number;
    /** Estimated USD cost for this turn. */
    costUsd: number;
    /** Normalized model name (e.g. "sonnet", "gpt-5.2"). */
    model: string;
    /** ISO 8601 timestamp of the turn, or null if unavailable. */
    timestamp: string | null;
}
/** Models considered expensive (should not be used for heartbeat/cron tasks). */
export declare const EXPENSIVE_MODELS: Set<string>;
export interface AuditReport {
    scannedAt: Date;
    daysScanned: number;
    agentsFound: string[];
    totalSessions: number;
    totalCostUsd: number;
    totalTokens: number;
    findings: WasteFinding[];
    monthlySavingsUsd: number;
}
//# sourceMappingURL=models.d.ts.map