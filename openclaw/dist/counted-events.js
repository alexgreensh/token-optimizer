"use strict";
Object.defineProperty(exports, "__esModule", { value: true });
exports.countedEvents = countedEvents;
/** Read-time exclusions for the append-only savings ledgers. */
function countedEvents(rows, kind) {
    const seen = new Map();
    // A full retry normally reverses the original estimate. When a block
    // received no credit, only the extra message cost remains to be charged.
    const previews = new Map();
    const counted = [];
    for (const item of rows) {
        const row = item;
        const session = typeof row.session_id === "string" ? row.session_id : "";
        if (/^(?:test-session-|failwire-|f3bench-sess|unit-c-never|torture-|sess_test)/.test(session) || /^codex-sess-\d+$/.test(session))
            continue;
        const type = String(kind === "savings" ? row.event_type ?? "" : row.feature ?? "");
        if (kind === "savings" && /^tool_archive(?:_refetch_block)?$/.test(type) &&
            /claude-in-chrome__computer|computer_use__|[Ss]creenshot/.test([row.detail, row.tool_name, row.tool].map((value) => String(value ?? "")).join(" ")))
            continue;
        if (row.tier === "opportunity")
            continue;
        const saved = kind === "savings" ? Number(row.tokens_saved) : Number(row.original_tokens) - Number(row.compressed_tokens);
        // Older gateways logged the digest even in warn mode, and empty
        // fallback diffs as savings. A hook decision alone proves no delivery.
        if (kind === "compression" && /^(?:structure_map(?:_beta)?|delta_read)$/.test(type)) {
            const key = JSON.stringify([session, type, row.command_pattern,
                row.original_tokens === 0 ? row.compressed_tokens : row.original_tokens]);
            if (saved > 0) {
                previews.delete(key);
                if (row.verified !== 1 || row.quality_preserved !== 1) {
                    if (session && row.command_pattern && row.detail === type && row.quality_preserved === 1
                        && Number(row.compressed_tokens) >= 0)
                        previews.set(key, Number(row.compressed_tokens));
                    continue;
                }
            }
            else if (row.detail === "full retry" && row.original_tokens === 0 && previews.has(key)) {
                counted.push({ ...item, compressed_tokens: previews.get(key) });
                previews.delete(key);
                continue;
            }
        }
        const ts = Date.parse(String(row.timestamp ?? ""));
        if (!session || !(saved > 0) || !Number.isFinite(ts)) {
            counted.push(item);
            continue;
        }
        const parts = kind === "savings"
            ? [session, type, row.tokens_saved, row.detail ?? ""]
            : [session, type, row.command_pattern ?? "", row.original_tokens, row.compressed_tokens];
        const key = JSON.stringify(parts);
        const prior = seen.get(key) ?? [];
        const twin = prior.some((time) => Math.abs(ts - time) <= 3000);
        prior.push(ts);
        seen.set(key, prior);
        if (!twin)
            counted.push(item);
    }
    return counted;
}
//# sourceMappingURL=counted-events.js.map