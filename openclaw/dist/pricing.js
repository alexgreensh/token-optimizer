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
exports.UNKNOWN_DAY_BASIS = exports.DEFAULT_PRICING = exports.PRICING_TIER_LABELS = void 0;
exports.tierMultiplier = tierMultiplier;
exports.loadPricingTier = loadPricingTier;
exports.applySonnetIntroPricing = applySonnetIntroPricing;
exports.claudePricingKey = claudePricingKey;
exports.pricedPrefixKey = pricedPrefixKey;
exports.getPricing = getPricing;
exports.resetPricingCache = resetPricingCache;
exports.normalizeModelName = normalizeModelName;
exports.referenceCardKey = referenceCardKey;
exports.stripRoutePrefixes = stripRoutePrefixes;
exports.stripClaudeRouteDecorations = stripClaudeRouteDecorations;
exports.simulateModelSwitch = simulateModelSwitch;
exports.utcDay = utcDay;
exports.cheapestCard = cheapestCard;
exports.floorCard = floorCard;
exports.datedCard = datedCard;
exports.unknownDayBasis = unknownDayBasis;
exports.calculateCost = calculateCost;
const fs = __importStar(require("fs"));
const path = __importStar(require("path"));
const prices_generated_1 = require("./prices.generated");
/** Pricing tier labels for display. */
exports.PRICING_TIER_LABELS = {
    anthropic: "Anthropic API (direct)",
    "vertex-global": "Google Vertex AI (global)",
    "vertex-regional": "Google Vertex AI (regional, +10%)",
    bedrock: "AWS Bedrock",
};
/**
 * Get the cost multiplier for a pricing tier.
 * Only vertex-regional charges differently (10% surcharge on Claude models).
 * All other tiers use base Anthropic rates.
 */
function tierMultiplier(tier, model) {
    if (tier !== "vertex-regional")
        return 1;
    // Every Claude card, family or generation (opus-4-8, fable-5-1, ...), carries
    // the regional surcharge; the generated table adds generations over time.
    return /^(fable|mythos|opus|sonnet|haiku)(-\d+)*(-legacy)?$/.test(model) ? 1.1 : 1;
}
const HOME_DIR = process.env.HOME ?? process.env.USERPROFILE ?? "";
const TIER_CONFIG_DIR = path.join(HOME_DIR, ".openclaw", "token-optimizer");
const TIER_CONFIG_PATH = path.join(TIER_CONFIG_DIR, "config.json");
/** Load the user's selected pricing tier from config. Defaults to "anthropic". */
function loadPricingTier(openclawDir) {
    const configPath = openclawDir
        ? path.join(openclawDir, "token-optimizer", "config.json")
        : TIER_CONFIG_PATH;
    try {
        if (!fs.existsSync(configPath))
            return "anthropic";
        const data = JSON.parse(fs.readFileSync(configPath, "utf-8"));
        const tier = data?.pricingTier;
        if (tier && tier in exports.PRICING_TIER_LABELS)
            return tier;
        return "anthropic";
    }
    catch {
        return "anthropic";
    }
}
/** Default pricing (USD per token). Verified May 30, 2026. */
exports.DEFAULT_PRICING = {
    // Anthropic Claude (context windows: see claudeContextWindow() in quality.ts)
    // cacheWrite = 5m-TTL (1.25x input); cacheWrite1h = 1h-TTL (2x input).
    fable: { input: 10.0 / 1e6, output: 50.0 / 1e6, cacheRead: 1.0 / 1e6, cacheWrite: 12.5 / 1e6, cacheWrite1h: 20.0 / 1e6 },
    opus: { input: 5.0 / 1e6, output: 25.0 / 1e6, cacheRead: 0.5 / 1e6, cacheWrite: 6.25 / 1e6, cacheWrite1h: 10.0 / 1e6 },
    // Generation cards priced off-family (platform.claude.com pricing, verified 2026-09-24):
    // Fable/Mythos 5.1 cache reads are 0.025x input; Opus 5.5 is $4/$20 with 0.05x reads.
    "fable-5-1": { input: 10.0 / 1e6, output: 50.0 / 1e6, cacheRead: 0.25 / 1e6, cacheWrite: 12.5 / 1e6, cacheWrite1h: 20.0 / 1e6 },
    "opus-5-5": { input: 4.0 / 1e6, output: 20.0 / 1e6, cacheRead: 0.2 / 1e6, cacheWrite: 5.0 / 1e6, cacheWrite1h: 8.0 / 1e6 },
    sonnet: { input: 3.0 / 1e6, output: 15.0 / 1e6, cacheRead: 0.3 / 1e6, cacheWrite: 3.75 / 1e6, cacheWrite1h: 6.0 / 1e6 },
    haiku: { input: 1.0 / 1e6, output: 5.0 / 1e6, cacheRead: 0.1 / 1e6, cacheWrite: 1.25 / 1e6, cacheWrite1h: 2.0 / 1e6 },
    // OpenAI GPT-5 family
    "gpt-5.6-sol": { input: 5.0 / 1e6, output: 30.0 / 1e6, cacheRead: 0.50 / 1e6, cacheWrite: 6.25 / 1e6 },
    "gpt-5.6-terra": { input: 2.0 / 1e6, output: 12.0 / 1e6, cacheRead: 0.20 / 1e6, cacheWrite: 2.50 / 1e6 },
    "gpt-5.6-luna": { input: 0.20 / 1e6, output: 1.20 / 1e6, cacheRead: 0.02 / 1e6, cacheWrite: 0.25 / 1e6 },
    "gpt-5.5-pro": { input: 30.0 / 1e6, output: 180.0 / 1e6, cacheRead: 30.0 / 1e6, cacheWrite: 0 }, // cache N/A per OpenAI; billed at full input rate
    "gpt-5.5": { input: 5.0 / 1e6, output: 30.0 / 1e6, cacheRead: 0.50 / 1e6, cacheWrite: 0 },
    "gpt-5.4": { input: 2.5 / 1e6, output: 15.0 / 1e6, cacheRead: 0.25 / 1e6, cacheWrite: 0 },
    "gpt-5.4-mini": { input: 0.75 / 1e6, output: 4.5 / 1e6, cacheRead: 0.075 / 1e6, cacheWrite: 0 },
    "gpt-5.4-nano": { input: 0.20 / 1e6, output: 1.25 / 1e6, cacheRead: 0.02 / 1e6, cacheWrite: 0 },
    "gpt-5.3-codex": { input: 1.75 / 1e6, output: 14.0 / 1e6, cacheRead: 0.175 / 1e6, cacheWrite: 0 },
    "gpt-5.2-codex": { input: 1.75 / 1e6, output: 14.0 / 1e6, cacheRead: 0.175 / 1e6, cacheWrite: 0 },
    "gpt-5.2": { input: 1.75 / 1e6, output: 14.0 / 1e6, cacheRead: 0.175 / 1e6, cacheWrite: 0 },
    "gpt-5.1-codex-mini": { input: 0.25 / 1e6, output: 2.0 / 1e6, cacheRead: 0.025 / 1e6, cacheWrite: 0 },
    "gpt-5.1-codex": { input: 1.25 / 1e6, output: 10.0 / 1e6, cacheRead: 0.125 / 1e6, cacheWrite: 0 },
    "gpt-5.1": { input: 1.25 / 1e6, output: 10.0 / 1e6, cacheRead: 0.125 / 1e6, cacheWrite: 0 },
    "gpt-5-codex": { input: 1.25 / 1e6, output: 10.0 / 1e6, cacheRead: 0.125 / 1e6, cacheWrite: 0 },
    "gpt-5": { input: 1.25 / 1e6, output: 10.0 / 1e6, cacheRead: 0.125 / 1e6, cacheWrite: 0 },
    "gpt-5-mini": { input: 0.25 / 1e6, output: 2.0 / 1e6, cacheRead: 0.025 / 1e6, cacheWrite: 0 },
    "gpt-5-nano": { input: 0.05 / 1e6, output: 0.4 / 1e6, cacheRead: 0.005 / 1e6, cacheWrite: 0 },
    // OpenAI GPT-4 family
    "gpt-4.1": { input: 2.0 / 1e6, output: 8.0 / 1e6, cacheRead: 0.5 / 1e6, cacheWrite: 0 },
    "gpt-4.1-mini": { input: 0.4 / 1e6, output: 1.6 / 1e6, cacheRead: 0.1 / 1e6, cacheWrite: 0 },
    "gpt-4.1-nano": { input: 0.1 / 1e6, output: 0.4 / 1e6, cacheRead: 0.025 / 1e6, cacheWrite: 0 },
    "gpt-4o": { input: 2.5 / 1e6, output: 10.0 / 1e6, cacheRead: 1.25 / 1e6, cacheWrite: 0 },
    "gpt-4o-mini": { input: 0.15 / 1e6, output: 0.6 / 1e6, cacheRead: 0.075 / 1e6, cacheWrite: 0 },
    // OpenAI reasoning (o3 is $2/$8, NOT $0.40/$1.60 which was batch pricing)
    "o3": { input: 2.0 / 1e6, output: 8.0 / 1e6, cacheRead: 0.5 / 1e6, cacheWrite: 0 },
    "o3-pro": { input: 20.0 / 1e6, output: 80.0 / 1e6, cacheRead: 5.0 / 1e6, cacheWrite: 0 },
    "o3-mini": { input: 1.1 / 1e6, output: 4.4 / 1e6, cacheRead: 0.55 / 1e6, cacheWrite: 0 },
    "o4-mini": { input: 1.10 / 1e6, output: 4.40 / 1e6, cacheRead: 0.275 / 1e6, cacheWrite: 0 },
    // Google Gemini
    "gemini-3.5-flash": { input: 1.5 / 1e6, output: 9.0 / 1e6, cacheRead: 0.15 / 1e6, cacheWrite: 0 },
    "gemini-3.1-pro-preview": { input: 2.0 / 1e6, output: 12.0 / 1e6, cacheRead: 0.20 / 1e6, cacheWrite: 0 },
    "gemini-3.1-flash-lite": { input: 0.25 / 1e6, output: 1.5 / 1e6, cacheRead: 0.025 / 1e6, cacheWrite: 0 },
    "gemini-3-pro": { input: 2.0 / 1e6, output: 12.0 / 1e6, cacheRead: 0.20 / 1e6, cacheWrite: 0 },
    "gemini-3-flash": { input: 0.5 / 1e6, output: 3.0 / 1e6, cacheRead: 0.05 / 1e6, cacheWrite: 0 },
    "gemini-3.1-pro": { input: 2.0 / 1e6, output: 12.0 / 1e6, cacheRead: 0.20 / 1e6, cacheWrite: 0 },
    "gemini-2.5-pro": { input: 1.25 / 1e6, output: 10.0 / 1e6, cacheRead: 0.125 / 1e6, cacheWrite: 0 },
    "gemini-2.5-flash": { input: 0.3 / 1e6, output: 2.5 / 1e6, cacheRead: 0.03 / 1e6, cacheWrite: 0 },
    "gemini-2.5-flash-lite": { input: 0.1 / 1e6, output: 0.4 / 1e6, cacheRead: 0.01 / 1e6, cacheWrite: 0 },
    "gemini-2.0-flash": { input: 0.1 / 1e6, output: 0.4 / 1e6, cacheRead: 0, cacheWrite: 0 },
    "gemini-2.0-flash-lite": { input: 0.075 / 1e6, output: 0.3 / 1e6, cacheRead: 0, cacheWrite: 0 },
    "gemini-flash-lite": { input: 0.1 / 1e6, output: 0.4 / 1e6, cacheRead: 0, cacheWrite: 0 },
    // DeepSeek
    "deepseek-v3": { input: 0.28 / 1e6, output: 0.42 / 1e6, cacheRead: 0.028 / 1e6, cacheWrite: 0 },
    "deepseek-r1": { input: 0.55 / 1e6, output: 2.19 / 1e6, cacheRead: 0, cacheWrite: 0 },
    // Alibaba Qwen
    "qwen3": { input: 0.30 / 1e6, output: 1.20 / 1e6, cacheRead: 0, cacheWrite: 0 },
    "qwen3-mini": { input: 0.08 / 1e6, output: 0.32 / 1e6, cacheRead: 0, cacheWrite: 0 },
    "qwen-coder": { input: 0.15 / 1e6, output: 0.60 / 1e6, cacheRead: 0, cacheWrite: 0 },
    // Moonshot Kimi
    "kimi-k2.5": { input: 0.50 / 1e6, output: 2.00 / 1e6, cacheRead: 0, cacheWrite: 0 },
    // MiniMax
    "minimax-2": { input: 0.30 / 1e6, output: 1.10 / 1e6, cacheRead: 0, cacheWrite: 0 },
    // Zhipu GLM
    "glm-4.7": { input: 0.48 / 1e6, output: 0.96 / 1e6, cacheRead: 0, cacheWrite: 0 },
    "glm-4.7-flash": { input: 0.04 / 1e6, output: 0.04 / 1e6, cacheRead: 0, cacheWrite: 0 },
    // Xiaomi MiMo
    "mimo-flash": { input: 0.20 / 1e6, output: 0.40 / 1e6, cacheRead: 0, cacheWrite: 0 },
    // Mistral (Large 3 pricing, not legacy Large 2)
    "mistral-large": { input: 0.5 / 1e6, output: 1.5 / 1e6, cacheRead: 0, cacheWrite: 0 },
    "mistral-small": { input: 0.10 / 1e6, output: 0.30 / 1e6, cacheRead: 0, cacheWrite: 0 },
    // xAI Grok
    "grok-4": { input: 3.0 / 1e6, output: 15.0 / 1e6, cacheRead: 0, cacheWrite: 0 },
    // Local models (Ollama, free but track tokens)
    "local": { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
};
const OPENAI_LONG_CONTEXT_INPUT_THRESHOLD = 272_000;
const OPENAI_LONG_CONTEXT_PRICING = {
    "gpt-5.6-sol": { input: 10.0 / 1e6, output: 45.0 / 1e6, cacheRead: 1.0 / 1e6, cacheWrite: 12.50 / 1e6 },
    "gpt-5.6-terra": { input: 4.0 / 1e6, output: 18.0 / 1e6, cacheRead: 0.40 / 1e6, cacheWrite: 5.0 / 1e6 },
    "gpt-5.6-luna": { input: 0.40 / 1e6, output: 1.80 / 1e6, cacheRead: 0.04 / 1e6, cacheWrite: 0.50 / 1e6 },
};
// Sonnet 5 introductory pricing ($2/$10; cacheRead 0.2, cacheWrite 2.5[5m]/4.0[1h]) is in
// effect through 2026-08-31; the STANDARD rate ($3/$15) resumes 2026-09-01. DEFAULT_PRICING
// above holds the canonical standard card; while the window is open we swap the introductory
// card in, so dollar figures stay accurate today AND flip back automatically. Production reads
// the wall clock; TOKEN_OPTIMIZER_PRICING_AS_OF (YYYY-MM-DD) pins it for deterministic tests.
// The single "sonnet" bucket cannot isolate Sonnet 5, so Sonnet 4.6 is repriced too (accepted
// 2026-07-10). Mirrors measure.py `_apply_sonnet_intro_pricing`.
const SONNET_INTRO_UNTIL = Date.parse("2026-09-01T00:00:00Z");
const SONNET_STANDARD = { input: 3.0 / 1e6, output: 15.0 / 1e6, cacheRead: 0.3 / 1e6, cacheWrite: 3.75 / 1e6, cacheWrite1h: 6.0 / 1e6 };
const SONNET_INTRO = { input: 2.0 / 1e6, output: 10.0 / 1e6, cacheRead: 0.2 / 1e6, cacheWrite: 2.5 / 1e6, cacheWrite1h: 4.0 / 1e6 };
/** Swap the sonnet card to the introductory rate while it is in effect (idempotent). Returns
 * true when introductory pricing is active. `asOf` (epoch ms) overrides both env and clock. */
function applySonnetIntroPricing(asOf) {
    const env = process.env.TOKEN_OPTIMIZER_PRICING_AS_OF;
    const now = asOf ?? (env ? Date.parse(env + "T00:00:00Z") : Date.now());
    void now;
    exports.DEFAULT_PRICING.sonnet = { ...SONNET_INTRO };
    return true;
}
applySonnetIntroPricing();
// The auto-refreshed table (scripts/refresh_prices.py, rewritten daily in CI and
// shipped with each release) wins over the literals above, which stay as the
// fallback. Read at module load; no network, no file I/O.
Object.assign(exports.DEFAULT_PRICING, prices_generated_1.GENERATED_PRICING);
Object.assign(OPENAI_LONG_CONTEXT_PRICING, prices_generated_1.GENERATED_OPENAI_LONG_CONTEXT_PRICING);
// Gemini bills a whole request at a higher rate once its prompt passes 200k
// tokens. Rates come only from the generated table.
const GEMINI_LONG_CONTEXT_INPUT_THRESHOLD = 200_000;
const GEMINI_LONG_CONTEXT_PRICING = { ...prices_generated_1.GENERATED_GEMINI_LONG_CONTEXT_PRICING };
// Claude Haiku 5.5 is priced by prompt length: a request whose full prompt
// (input + cache reads + cache writes) is over 100K tokens pays 5x on every rate.
const ANTHROPIC_LONG_CONTEXT_INPUT_THRESHOLD = 100_000;
const ANTHROPIC_LONG_CONTEXT_PRICING = { ...prices_generated_1.GENERATED_ANTHROPIC_LONG_CONTEXT_PRICING };
const CLAUDE_GENERATION_RE = /(fable|mythos|opus|sonnet|haiku)[-._]?(\d+)(?:[-._](\d{1,2}))?(?![0-9])/;
// Claude 3-era ids put the version before the family ("claude-3-5-sonnet-20241022").
const CLAUDE_LEGACY_ID_RE = /claude-(\d)(?:[-.](\d))?-(opus|sonnet|haiku)(?![a-z])/;
/**
 * Rate-card key for a Claude generation ("opus-5-5", then "opus-5"). Labels and
 * savings mixes stay on the family key ("opus"); only pricing needs the
 * generation, because generations are priced differently (Opus 5.5 $4/$20,
 * Opus 4.1 $15/$75, Fable 5.1 cache reads $0.25). Cards come from the
 * auto-refreshed prices.generated.ts. Mirrors measure.py `_claude_price_key`.
 */
function claudePricingKey(modelId, table = exports.DEFAULT_PRICING) {
    if (typeof modelId !== "string" || !modelId)
        return null;
    const id = modelId.toLowerCase();
    const legacy = CLAUDE_LEGACY_ID_RE.exec(id);
    if (legacy) {
        const [, lMajor, lMinor, lFamily] = legacy;
        const keys = lMinor ? [`${lFamily}-${lMajor}-${lMinor}`, `${lFamily}-${lMajor}`] : [`${lFamily}-${lMajor}`];
        if (lFamily === "sonnet")
            keys.push("sonnet-legacy");
        for (const key of keys)
            if (Object.prototype.hasOwnProperty.call(table, key))
                return key;
        return null;
    }
    const g = CLAUDE_GENERATION_RE.exec(id);
    if (!g)
        return null;
    const [, family, major, minor] = g;
    const families = family === "mythos" ? [family, "fable"] : [family];
    for (const fam of families) {
        const keys = minor ? [`${fam}-${major}-${minor}`, `${fam}-${major}`] : [`${fam}-${major}`];
        for (const key of keys)
            if (Object.prototype.hasOwnProperty.call(table, key))
                return key;
    }
    return family === "mythos" && Object.prototype.hasOwnProperty.call(table, "fable") ? "fable" : null;
}
/**
 * Longest priced OpenAI/Gemini id that the model id equals or extends, so a
 * dated snapshot ("gpt-5.4-mini-2026-03-05") prices as its base model and a new
 * model is priced the day the generated table has it.
 */
function pricedPrefixKey(modelId, table = exports.DEFAULT_PRICING) {
    if (!modelId)
        return null;
    const bare = modelId.toLowerCase().split("/").pop().split(":").pop();
    let best = null;
    for (const key of Object.keys(table)) {
        if (!/^(gpt-|o\d|gemini-)/.test(key))
            continue;
        if ((bare === key || bare.startsWith(key + "-")) && (!best || key.length > best.length))
            best = key;
    }
    return best;
}
/**
 * Load user-configured pricing from OpenClaw's config.
 * OpenClaw stores per-model pricing at models.providers.<provider>.models[].cost
 */
function loadUserPricing(openclawDir) {
    const configPath = path.join(openclawDir, "openclaw.json");
    if (!fs.existsSync(configPath))
        return {};
    try {
        const config = JSON.parse(fs.readFileSync(configPath, "utf-8"));
        const providers = config?.models?.providers;
        if (!providers || typeof providers !== "object")
            return {};
        const userPricing = {};
        for (const [, provider] of Object.entries(providers)) {
            const p = provider;
            const models = p.models;
            if (!Array.isArray(models))
                continue;
            for (const model of models) {
                const name = model.name;
                const cost = model.cost;
                if (!name || !cost)
                    continue;
                const normalized = normalizeModelName(name);
                if (!normalized)
                    continue;
                const base = exports.DEFAULT_PRICING[normalized] ?? {
                    input: 0,
                    output: 0,
                    cacheRead: 0,
                    cacheWrite: 0,
                };
                const parseCost = (value, fallback) => {
                    if (value === undefined || value === null)
                        return fallback;
                    const numeric = typeof value === "number" ? value : Number(value);
                    return Number.isFinite(numeric) && numeric >= 0 ? numeric / 1e6 : fallback;
                };
                const input = parseCost(cost.input, base.input);
                const output = parseCost(cost.output, base.output);
                const cacheRead = parseCost(cost.cacheRead, base.cacheRead);
                const cacheWrite = parseCost(cost.cacheWrite, base.cacheWrite);
                let cacheWrite1h = base.cacheWrite1h;
                if (cost.cacheWrite1h !== undefined) {
                    cacheWrite1h = parseCost(cost.cacheWrite1h, base.cacheWrite1h ?? cacheWrite);
                }
                else if (cost.input !== undefined) {
                    cacheWrite1h = input * 2;
                }
                else if (cost.cacheWrite !== undefined) {
                    cacheWrite1h = cacheWrite * 1.6;
                }
                userPricing[normalized] = {
                    input,
                    output,
                    cacheRead,
                    cacheWrite,
                    cacheWrite1h,
                };
            }
        }
        return userPricing;
    }
    catch {
        return {};
    }
}
let _mergedPricing = null;
/**
 * Memoizes {@link normalizeModelName}. Model-id strings repeat heavily across a
 * session's records and across sessions, so caching the result of the ~60-branch
 * match below turns repeat lookups into O(1). Keyed on the raw model id; values
 * may be null, so membership is tested with Map.has (not a falsy check) to
 * distinguish a cached null from a miss. Cleared by {@link resetPricingCache}.
 */
const _normalizeCache = new Map();
/** Get pricing with user overrides merged on top of defaults. */
function getPricing(openclawDir) {
    if (_mergedPricing)
        return _mergedPricing;
    const merged = { ...exports.DEFAULT_PRICING };
    if (openclawDir) {
        const userPricing = loadUserPricing(openclawDir);
        for (const [key, rates] of Object.entries(userPricing)) {
            if (key === "__proto__" || key === "constructor" || key === "prototype")
                continue;
            merged[key] = rates;
        }
    }
    _mergedPricing = merged;
    return merged;
}
/** Reset cached pricing (for testing or config reload). */
function resetPricingCache() {
    _mergedPricing = null;
    _normalizeCache.clear();
}
/**
 * Normalize a model ID into a pricing key.
 * Handles provider prefixes (anthropic/claude-sonnet-4-6 -> sonnet)
 * and version suffixes (gpt-5.2-2026-03 -> gpt-5.2).
 */
function normalizeModelName(modelId) {
    if (_normalizeCache.has(modelId)) {
        return _normalizeCache.get(modelId);
    }
    const result = computeNormalizedModelName(modelId);
    // Bound defensively: the distinct-model-id set is small and finite in practice,
    // but cap so a pathological stream of unique ids can't grow the cache unbounded.
    if (_normalizeCache.size < 4096)
        _normalizeCache.set(modelId, result);
    return result;
}
function computeNormalizedModelName(modelId) {
    if (!modelId || modelId.startsWith("<"))
        return null;
    // Strip one or more provider prefixes:
    // openai/gpt-4o, openrouter/openai/gpt-4o, anthropic:claude-sonnet-4-6.
    const m = stripProviderPrefixes(modelId).replace(/[\s_]+/g, "-");
    // Anthropic
    if (m.includes("fable"))
        return "fable";
    if (m.includes("opus"))
        return "opus";
    if (m.includes("sonnet"))
        return "sonnet";
    if (m.includes("haiku"))
        return "haiku";
    // OpenAI GPT-5 family (most-specific first to prevent prefix shadowing)
    if (m.includes("gpt-5.6")) {
        if (m.includes("terra"))
            return "gpt-5.6-terra";
        if (m.includes("luna"))
            return "gpt-5.6-luna";
        return "gpt-5.6-sol";
    }
    if (m.includes("gpt-5.5-pro"))
        return "gpt-5.5-pro";
    if (m.includes("gpt-5.5"))
        return "gpt-5.5";
    if (m.includes("gpt-5.4") && m.includes("nano"))
        return "gpt-5.4-nano";
    if (m.includes("gpt-5.4") && m.includes("mini"))
        return "gpt-5.4-mini";
    if (m.includes("gpt-5.4"))
        return "gpt-5.4";
    if (m.includes("gpt-5.3") && m.includes("codex"))
        return "gpt-5.3-codex";
    if (m.includes("gpt-5.2") && m.includes("codex"))
        return "gpt-5.2-codex";
    if (m.includes("gpt-5.2"))
        return "gpt-5.2";
    if (m.includes("gpt-5.1") && m.includes("codex") && m.includes("mini"))
        return "gpt-5.1-codex-mini";
    if (m.includes("gpt-5.1") && m.includes("codex"))
        return "gpt-5.1-codex";
    if (m.includes("gpt-5.1"))
        return "gpt-5.1";
    if (m.includes("gpt-5") && m.includes("codex"))
        return "gpt-5-codex";
    if (m.includes("gpt-5") && m.includes("nano"))
        return "gpt-5-nano";
    if (m.includes("gpt-5") && m.includes("mini"))
        return "gpt-5-mini";
    if (m.includes("gpt-5"))
        return "gpt-5";
    // OpenAI GPT-4 family
    if (m.includes("gpt-4.1") && m.includes("nano"))
        return "gpt-4.1-nano";
    if (m.includes("gpt-4.1") && m.includes("mini"))
        return "gpt-4.1-mini";
    if (m.includes("gpt-4.1"))
        return "gpt-4.1";
    if (m.includes("gpt-4o-mini"))
        return "gpt-4o-mini";
    if (m.includes("gpt-4o"))
        return "gpt-4o";
    // OpenAI reasoning
    if (m.includes("o4-mini"))
        return "o4-mini";
    if (m.includes("o3-mini"))
        return "o3-mini";
    if (m.includes("o3-pro"))
        return "o3-pro";
    if (m === "o3" || m.startsWith("o3-"))
        return "o3";
    // Google Gemini (most-specific first to prevent prefix shadowing)
    if (m.includes("gemini") && m.includes("3.5") && m.includes("flash"))
        return "gemini-3.5-flash";
    if (m.includes("gemini") && m.includes("3.1") && m.includes("pro") && m.includes("preview"))
        return "gemini-3.1-pro-preview";
    if (m.includes("gemini") && m.includes("3.1") && m.includes("flash") && m.includes("lite"))
        return "gemini-3.1-flash-lite";
    if (m.includes("gemini") && m.includes("3.1") && m.includes("pro"))
        return "gemini-3.1-pro";
    if (m.includes("gemini") && m.includes("2.5") && m.includes("flash") && m.includes("lite"))
        return "gemini-2.5-flash-lite";
    if (m.includes("gemini") && m.includes("2.5") && m.includes("flash"))
        return "gemini-2.5-flash";
    if (m.includes("gemini") && m.includes("2.5") && m.includes("pro"))
        return "gemini-2.5-pro";
    if (m.includes("2.0") && m.includes("flash") && m.includes("lite"))
        return "gemini-2.0-flash-lite";
    if (m.includes("2.0") && m.includes("flash"))
        return "gemini-2.0-flash";
    if (m.includes("gemini-3") && m.includes("flash"))
        return "gemini-3-flash";
    if (m.includes("gemini-3") && m.includes("pro"))
        return "gemini-3-pro";
    if (m.includes("flash-lite") || m.includes("flash_lite"))
        return "gemini-flash-lite";
    // DeepSeek
    if (m.includes("deepseek") && (m.includes("r1") || m.includes("reasoner")))
        return "deepseek-r1";
    if (m.includes("deepseek") && (m.includes("v3") || m.includes("chat")))
        return "deepseek-v3";
    if (m.includes("deepseek"))
        return "deepseek-v3";
    // Alibaba Qwen
    if (m.includes("qwen") && m.includes("coder"))
        return "qwen-coder";
    if (m.includes("qwen3") && m.includes("mini"))
        return "qwen3-mini";
    if (m.includes("qwen3") || m.includes("qwen-3"))
        return "qwen3";
    if (m.includes("qwen"))
        return "qwen3";
    // Moonshot Kimi
    if (m.includes("kimi") || m.includes("moonshot"))
        return "kimi-k2.5";
    // MiniMax
    if (m.includes("minimax"))
        return "minimax-2";
    // Zhipu GLM
    if (m.includes("glm") && m.includes("flash"))
        return "glm-4.7-flash";
    if (m.includes("glm"))
        return "glm-4.7";
    // Xiaomi MiMo
    if (m.includes("mimo"))
        return "mimo-flash";
    // Mistral
    if (m.includes("mistral") && (m.includes("large") || m.includes("123")))
        return "mistral-large";
    if (m.includes("mistral") && m.includes("small"))
        return "mistral-small";
    if (m.includes("mistral"))
        return "mistral-large";
    // xAI Grok
    if (m.includes("grok"))
        return "grok-4";
    // Local models (Ollama, LM Studio, etc.)
    if (m.includes("ollama") || m.includes("local") || m.includes("lmstudio"))
        return "local";
    // Unknown model, return lowercased for consistent pricing lookup
    return m;
}
const KNOWN_PROVIDER_PREFIXES = new Set([
    "anthropic", "openai", "google", "gemini", "vertex", "bedrock",
    "openrouter", "gateway", "litellm", "azure", "aws",
]);
function stripProviderPrefixes(modelId) {
    let value = modelId.trim().toLowerCase();
    while (true) {
        const slash = value.indexOf("/");
        const colon = value.indexOf(":");
        if (slash === -1 && colon === -1)
            return value;
        const useSlash = slash !== -1 && (colon === -1 || slash < colon);
        const idx = useSlash ? slash : colon;
        const delimiter = useSlash ? "/" : ":";
        const prefix = value.slice(0, idx);
        const rest = value.slice(idx + 1);
        if (!rest || !/[a-z]/.test(rest))
            return value;
        if (delimiter === "/" || KNOWN_PROVIDER_PREFIXES.has(prefix)) {
            value = rest;
            continue;
        }
        return value;
    }
}
const CLAUDE_FAMILY_KEY = /^(fable|mythos|opus|sonnet|haiku)(?:-\d+){0,2}$/;
/**
 * Rate-card key that values a model in the routing comparison. Every Claude
 * generation of a family is valued at that family's newest generation card, in
 * both the baseline and the current arm, so a vendor price change between
 * generations cannot register as a routing saving. Other models stand for
 * themselves. The exact-card cost is reported separately as the generation gap.
 */
function referenceCardKey(key, dir) {
    const legacy = key === "sonnet-legacy";
    const m = legacy ? null : CLAUDE_FAMILY_KEY.exec(key);
    if (!legacy && !m)
        return key;
    const family = legacy ? "sonnet" : m[1] === "mythos" ? "fable" : m[1];
    const table = getPricing(dir);
    const generation = new RegExp(`^${family}-(\\d+)(?:-(\\d+))?$`);
    let best = null;
    for (const candidate of Object.keys(table)) {
        const g = generation.exec(candidate);
        if (!g)
            continue;
        const major = Number(g[1]), minor = Number(g[2] ?? 0);
        if (!best || major > best.major || (major === best.major && minor > best.minor))
            best = { major, minor, key: candidate };
    }
    if (best)
        return best.key;
    return Object.prototype.hasOwnProperty.call(table, family) ? family : key;
}
const ROUTE_REGION_TOKENS = new Set([
    "amazon", "us", "us-gov", "eu", "ap", "apac", "au", "ca", "cn", "global", "jp", "sa", "me", "af", "il",
]);
/**
 * Drop the routing wrapper around a model id: gateway or provider path
 * segments ("openrouter/anthropic/", "github-copilot/", "amazon-bedrock/"),
 * dotted region and provider chains ("us.anthropic.", "global.anthropic."), and
 * a colon-separated provider tag. Dots inside a version ("claude-3.5-sonnet",
 * "gpt-4.1") are never cut.
 */
function stripRoutePrefixes(modelId) {
    let value = modelId.trim().toLowerCase();
    while (true) {
        for (;;) {
            const dot = value.indexOf(".");
            if (dot <= 0)
                break;
            const token = value.slice(0, dot);
            if (!KNOWN_PROVIDER_PREFIXES.has(token) && !ROUTE_REGION_TOKENS.has(token))
                break;
            value = value.slice(dot + 1);
        }
        const slash = value.indexOf("/");
        const colon = value.indexOf(":");
        if (slash === -1 && colon === -1)
            return value;
        const useSlash = slash !== -1 && (colon === -1 || slash < colon);
        const idx = useSlash ? slash : colon;
        const rest = value.slice(idx + 1);
        if (!rest || !/[a-z]/.test(rest))
            return value;
        if (useSlash || KNOWN_PROVIDER_PREFIXES.has(value.slice(0, idx))) {
            value = rest;
            continue;
        }
        return value;
    }
}
/**
 * A Claude model id without the decorations a route adds around it: the
 * provider and region prefix, a bedrock "-v1:0" version tag, a "[1m]" context
 * marker, a "-thinking" mode suffix, a "-latest" alias and a vertex "@date" snapshot. What is left
 * names the generation, which must still have its own rate card.
 */
function stripClaudeRouteDecorations(modelId) {
    let value = stripRoutePrefixes(modelId);
    for (;;) {
        const next = value
            .replace(/\[\d+[mk]\]$/, "")
            .replace(/-(?:thinking|latest)$/, "")
            .replace(/@(?:\d{8}|latest)$/, "")
            .replace(/-v\d+:\d+$/, "");
        if (next === value)
            return value;
        value = next;
    }
}
/**
 * Estimate cost delta if a different model was used.
 * Returns savings in USD and percentage.
 */
function simulateModelSwitch(tokens, currentModel, targetModel, openclawDir) {
    const currentCost = calculateCost(tokens, currentModel, openclawDir);
    const targetCost = calculateCost(tokens, targetModel, openclawDir);
    const savingsUsd = Math.max(0, currentCost - targetCost);
    const savingsPct = currentCost > 0 ? (savingsUsd / currentCost) * 100 : 0;
    return {
        currentCost: Math.round(currentCost * 10000) / 10000,
        targetCost: Math.round(targetCost * 10000) / 10000,
        savingsUsd: Math.round(savingsUsd * 10000) / 10000,
        savingsPct: Math.round(savingsPct * 10) / 10,
    };
}
exports.UNKNOWN_DAY_BASIS = "day unknown: priced at the cheaper of the model's dated cards";
const STAMP = /^(\d{4})-(\d{2})-(\d{2})[Tt ](\d{2})(?::(\d{2})(?::(\d{2})(?:[.,]\d+)?)?)?(?:([Zz])|([+-])(\d{2}):?(\d{2}))?$/;
/** Date.UTC of a YYYY-MM-DD prefix that names a real calendar day, else null. */
function calendarDay(text) {
    const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(text);
    if (!m)
        return null;
    const [y, mo, d] = [Number(m[1]), Number(m[2]), Number(m[3])];
    if (y < 1)
        return null; // as Python's date: year 1 to 9999
    const back = new Date(0);
    // Date.UTC maps years 0-99 to 1900-1999; setUTCFullYear keeps the year as written.
    back.setUTCFullYear(y, mo - 1, d);
    return back.getUTCFullYear() === y && back.getUTCMonth() === mo - 1 && back.getUTCDate() === d ? back.getTime() : null;
}
/** UTC billing day of a stamp; a bare day or a stamp with no offset is already UTC. null names no day.
 * One grammar with dated_cards.utc_day in Python (tests/fixtures/utc_day_stamps.json), never Date.parse. */
function utcDay(asOf) {
    if (asOf instanceof Date)
        return isNaN(asOf.getTime()) ? null : asOf.toISOString().slice(0, 10);
    if (typeof asOf !== "string")
        return null;
    const day = calendarDay(asOf);
    if (day === null)
        return null;
    if (asOf.length === 10)
        return new Date(day).toISOString().slice(0, 10);
    // A stamp with or without an offset is checked whole: an impossible clock (T24:00) names no day.
    const m = STAMP.exec(asOf);
    if (!m)
        return null;
    const [hour, minute, second, offH, offM] = [Number(m[4]), Number(m[5] ?? 0), Number(m[6] ?? 0), Number(m[9] ?? 0), Number(m[10] ?? 0)];
    if (hour > 23 || minute > 59 || second > 59 || offH > 23 || offM > 59)
        return null;
    const offset = (offH * 60 + offM) * (m[8] === "-" ? -1 : 1);
    const at = day + ((hour * 60 + minute - offset) * 60 + second) * 1000;
    const out = new Date(at);
    return isNaN(out.getTime()) || out.getUTCFullYear() < 1 || out.getUTCFullYear() > 9999 ? null : out.toISOString().slice(0, 10);
}
/** The card on which a request's own token mix costs least; the first on a tie. */
function cheapestCard(cards, cost) {
    let best = cards[0], bestCost = cost(cards[0]);
    for (const card of cards.slice(1)) {
        const value = cost(card);
        if (value < bestCost) {
            best = card;
            bestCost = value;
        }
    }
    return best;
}
/** A card for an unknown day when the token mix is unknown too: every rate, and every
 * gap between two prompt-token rates, at most what it is on any of the cards (dated_cards.floor_card). */
function floorCard(cards) {
    if (cards.length === 1)
        return cards[0];
    // Only rates every card names: a missing rate (cacheWrite1h) has its caller's own fallback.
    const fields = Object.keys(cards[0]).filter((f) => cards.every((c) => typeof c[f] === "number")).sort();
    const rate = (c, f) => c[f];
    const low = Object.fromEntries(fields.map((f) => [f, Math.min(...cards.map((c) => rate(c, f)))]));
    let scale = 1;
    // Gaps only between the classes one prompt token can be billed at; output never substitutes for one.
    const prompt = fields.filter((f) => f !== "output");
    for (const f of prompt)
        for (const g of prompt) {
            const gap = low[f] - low[g];
            if (gap > 0)
                scale = Math.min(scale, Math.max(0, Math.min(...cards.map((c) => rate(c, f) - rate(c, g)))) / gap);
        }
    const real = cards.find((c) => fields.every((f) => rate(c, f) === low[f]));
    if (real && scale === 1)
        return real;
    return Object.fromEntries(fields.map((f) => [f, low[f] * scale]));
}
/** Card in force on the usage day (UTC) when a list price has a dated step; null when none applies.
 * asOf undefined is now. Past usage with no usable day (null, "", garbage) takes the card its own
 * token mix (`cost`) is cheapest on, or with no mix the floor card. */
function datedCard(key, asOf, cost, long) {
    if (!Object.prototype.hasOwnProperty.call(prices_generated_1.GENERATED_DATED_PRICING, key))
        return null;
    // `long` is the current long-prompt card: then the steps' own long-prompt cards apply.
    const steps = prices_generated_1.GENERATED_DATED_PRICING[key].flatMap((s) => {
        const card = long ? s.longContext : s.card;
        return card ? [{ before: s.before, card }] : [];
    });
    const day = asOf === undefined
        ? (process.env.TOKEN_OPTIMIZER_PRICING_AS_OF || new Date().toISOString()).slice(0, 10) : utcDay(asOf);
    if (day === null) {
        const cards = [...steps.map((s) => s.card), long ?? exports.DEFAULT_PRICING[key]];
        return cost ? cheapestCard(cards, cost) : floorCard(cards);
    }
    return steps.find((step) => day < step.before)?.card ?? null;
}
/** UNKNOWN_DAY_BASIS when past usage of a dated model names no usable day, else undefined. */
function unknownDayBasis(model, openclawDir, asOf) {
    const { pricingKey, baseRates } = resolvePricing(model, openclawDir);
    const dated = !!baseRates && baseRates === exports.DEFAULT_PRICING[pricingKey] && Object.prototype.hasOwnProperty.call(prices_generated_1.GENERATED_DATED_PRICING, pricingKey);
    return dated && utcDay(asOf) === null ? exports.UNKNOWN_DAY_BASIS : undefined;
}
function resolvePricing(model, openclawDir) {
    const pricing = getPricing(openclawDir);
    // Own properties only: a model id like "__proto__" must not resolve to
    // Object.prototype (that produced a NaN cost).
    const own = (key) => Object.prototype.hasOwnProperty.call(pricing, key);
    const pricingKey = own(model)
        ? model
        : (claudePricingKey(model, pricing) ?? pricedPrefixKey(model, pricing) ?? normalizeModelName(model) ?? model);
    return { pricingKey, baseRates: own(pricingKey) ? pricing[pricingKey] : undefined };
}
/** Calculate USD cost. Uses user config pricing if available, then defaults.
 *
 * For Claude models pass cacheWriteSplit to apply
 * the correct per-TTL-tier rate (1h = 2x input; 5m = 1.25x input). When
 * the split is unavailable, or when a remainder is unsplit, those tokens use
 * the 5m rate.
 */
function calculateCost(tokens, model, openclawDir, cacheWriteSplit, asOf) {
    const { pricingKey, baseRates } = resolvePricing(model, openclawDir);
    // Unknown model with no user-configured pricing: return 0 (show tokens only)
    if (!baseRates)
        return 0;
    const requestInputTokens = tokens.input + tokens.cacheRead + tokens.cacheWrite;
    const [longTable, longThreshold] = pricingKey.startsWith("gemini-")
        ? [GEMINI_LONG_CONTEXT_PRICING, GEMINI_LONG_CONTEXT_INPUT_THRESHOLD]
        : Object.prototype.hasOwnProperty.call(ANTHROPIC_LONG_CONTEXT_PRICING, pricingKey)
            ? [ANTHROPIC_LONG_CONTEXT_PRICING, ANTHROPIC_LONG_CONTEXT_INPUT_THRESHOLD]
            : [OPENAI_LONG_CONTEXT_PRICING, OPENAI_LONG_CONTEXT_INPUT_THRESHOLD];
    const longCard = baseRates === exports.DEFAULT_PRICING[pricingKey]
        && requestInputTokens > longThreshold
        && Object.prototype.hasOwnProperty.call(longTable, pricingKey);
    const multiplier = tierMultiplier(loadPricingTier(openclawDir), pricingKey);
    const priceOn = (rates) => {
        let cacheWriteCost;
        let split1h = Math.max(0, cacheWriteSplit?.cacheWrite1hTokens ?? 0);
        let split5m = Math.max(0, cacheWriteSplit?.cacheWrite5mTokens ?? 0);
        if (split1h || split5m) {
            // a TTL split that exceeds the total cacheWrite (inconsistent upstream
            // parse / hand-edited history) would over-price — e.g. cw1h=50k on a 30k total
            // bills 50k tokens, a 67% overcharge. Scale the buckets down proportionally so
            // split1h + split5m never exceeds tokens.cacheWrite (mirrors measure.py's
            // apportioning, which keeps the class split <= the billed total).
            const cw = Math.max(0, tokens.cacheWrite);
            const splitSum = split1h + split5m;
            if (splitSum > cw && splitSum > 0) {
                const scale = cw / splitSum;
                split1h *= scale;
                split5m *= scale;
            }
            const rate1h = rates.cacheWrite1h ?? rates.cacheWrite;
            const unsplit = Math.max(0, cw - split1h - split5m);
            cacheWriteCost =
                split1h * rate1h +
                    (split5m + unsplit) * rates.cacheWrite;
        }
        else {
            cacheWriteCost = tokens.cacheWrite * rates.cacheWrite;
        }
        return (tokens.input * rates.input +
            tokens.output * rates.output +
            tokens.cacheRead * rates.cacheRead +
            cacheWriteCost) * multiplier;
    };
    // With no usable day, the card this request's own token mix costs least on.
    const rates = longCard
        ? datedCard(pricingKey, asOf, priceOn, longTable[pricingKey]) ?? longTable[pricingKey]
        : baseRates === exports.DEFAULT_PRICING[pricingKey] ? datedCard(pricingKey, asOf, priceOn) ?? baseRates : baseRates;
    return priceOn(rates);
}
//# sourceMappingURL=pricing.js.map