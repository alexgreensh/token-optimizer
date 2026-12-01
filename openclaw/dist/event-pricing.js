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
exports.UNKNOWN_DAY_BASIS = void 0;
exports.resolvePricedModel = resolvePricedModel;
exports.eventCard = eventCard;
exports.savingsEventClass = savingsEventClass;
exports.loadSavingsSessions = loadSavingsSessions;
exports.priceSavingsEvent = priceSavingsEvent;
const fs = __importStar(require("fs"));
const path = __importStar(require("path"));
const prices_generated_1 = require("./prices.generated");
const pricing_1 = require("./pricing");
Object.defineProperty(exports, "UNKNOWN_DAY_BASIS", { enumerable: true, get: function () { return pricing_1.UNKNOWN_DAY_BASIS; } });
function resolvePricedModel(model, openclawDir) {
    const pricing = (0, pricing_1.getPricing)(openclawDir);
    const own = (key) => Object.prototype.hasOwnProperty.call(pricing, key);
    if (own(model))
        return model;
    const bare = (0, pricing_1.stripRoutePrefixes)(model);
    const dated = bare.replace(/-(?:\d{8}|\d{4}-\d{2}-\d{2})$/, "");
    if (own(dated))
        return dated;
    // Claude ids also lose the route's version tag, context marker, mode suffix
    // and snapshot marker; the generation that remains must have its own card.
    const id = (0, pricing_1.stripClaudeRouteDecorations)(model);
    if (!/(?:^|[/:.])claude-/.test(id) && !/^(?:fable|mythos|opus|sonnet|haiku)[-._]?\d/.test(id))
        return null;
    if (!/^(?:(?:anthropic\/|anthropic\.)?claude-)?(?:\d+(?:[-.]\d+)?-(?:opus|sonnet|haiku)|(?:fable|mythos|opus|sonnet|haiku)[-._]?\d+(?:[-._]\d+)?)(?:-\d{8}(?:-v\d+:\d+)?)?$/.test(id))
        return null;
    const legacy = /(?:^|[/:.])claude-(\d+)(?:[-.](\d+))?-(opus|sonnet|haiku)(?=$|[-_:])/.exec(id);
    if (legacy) {
        const [, major, minor, family] = legacy;
        const exact = `${family}-${major}${minor ? `-${minor}` : ""}`;
        if (own(exact))
            return exact;
        if (family === "sonnet" && major === "3" && (!minor || minor === "5" || minor === "7") && own("sonnet-legacy")) {
            return "sonnet-legacy";
        }
        return null;
    }
    const generation = /(?:^|[^a-z])(fable|mythos|opus|sonnet|haiku)[-._]?(\d+)(?:[-._](\d{1,2})(?!\d))?/.exec(id);
    if (generation) {
        const [, family, major, minor] = generation;
        const exact = `${family}-${major}${minor ? `-${minor}` : ""}`;
        if (own(exact))
            return exact;
        if (family === "mythos") {
            const alias = `fable-${major}${minor ? `-${minor}` : ""}`;
            if (own(alias))
                return alias;
        }
        return null;
    }
    return null;
}
/** The card in force on the day a past event happened. With no usable day, the
 * cheaper of the model's dated cards, and the basis says so. A user's own rate wins. */
function eventCard(key, card, when, rate) {
    if (!Object.prototype.hasOwnProperty.call(prices_generated_1.GENERATED_DATED_PRICING, key) || card !== pricing_1.DEFAULT_PRICING[key])
        return { card };
    // The same UTC day as every other pricer (utcDay), not Date.parse.
    if (typeof when === "string" && (0, pricing_1.utcDay)(when) !== null)
        return { card: (0, pricing_1.datedCard)(key, when) ?? card };
    // No usable day: the card on which this event's own billing class is cheapest.
    return { card: (0, pricing_1.datedCard)(key, null, rate) ?? card, basis: pricing_1.UNKNOWN_DAY_BASIS };
}
const SAVINGS_EVENT_CLASSES = new Set(["input", "output", "cacheRead", "cacheWrite", "cacheWrite1h"]);
function savingsEventClass(value) {
    return typeof value === "string" && SAVINGS_EVENT_CLASSES.has(value) ? value : undefined;
}
function loadSavingsSessions(openclawDir) {
    const out = new Map();
    try {
        const rows = JSON.parse(fs.readFileSync(path.join(openclawDir, "token-optimizer", "session-history.json"), "utf8"));
        if (Array.isArray(rows))
            for (const row of rows)
                if (row && typeof row.sessionId === "string")
                    out.set(row.sessionId, row);
    }
    catch { /* session history not available */ }
    return out;
}
function priceSavingsEvent(tokens, eventType, session, openclawDir, tokenClass, when) {
    const amount = Number.isFinite(tokens) ? Math.abs(tokens) : 0;
    const sign = tokens < 0 ? -1 : 1;
    if (!session)
        return { cost: 0, unpricedTokens: amount, floorTokens: 0 };
    const output = tokenClass === undefined ? (eventType === "verbosity_steer" || eventType === "verbosity_steer_measured") : false;
    // With no stored billed class, a non-output event is priced at the input
    // rate: an honest floor, disclosed to the caller via floorTokens.
    const klass = tokenClass ?? (output ? "output" : "input");
    const floor = tokenClass === undefined && !output;
    const buckets = session.modelTokenBuckets;
    const weights = [];
    if (buckets && typeof buckets === "object") {
        for (const [model, bucket] of Object.entries(buckets)) {
            if (!bucket || typeof bucket !== "object")
                continue;
            const numeric = (v) => typeof v === "number" && Number.isFinite(v) && v > 0 ? v : 0;
            const weight = klass === "output" ? numeric(bucket.output)
                : klass === "cacheRead" ? numeric(bucket.cacheRead)
                    : klass === "cacheWrite" || klass === "cacheWrite1h" ? numeric(bucket.cacheWrite)
                        : numeric(bucket.input) + numeric(bucket.cacheRead) + numeric(bucket.cacheWrite);
            if (weight > 0)
                weights.push([model, weight]);
        }
    }
    if (weights.length === 0 && session.model && !buckets)
        weights.push([session.model, 1]);
    const total = weights.reduce((sum, [, weight]) => sum + weight, 0);
    if (!total)
        return { cost: 0, unpricedTokens: amount, floorTokens: 0 };
    let cost = 0, unpricedTokens = 0, floorTokens = 0;
    let priceBasis;
    for (const [model, weight] of weights) {
        const part = amount * weight / total;
        const key = resolvePricedModel(model, openclawDir);
        if (!key) {
            unpricedTokens += part;
            continue;
        }
        // A class the provider does not bill (missing or zero rate) reverts to the
        // fresh-input rate: on such a card new context is charged as input.
        const rateOn = (card) => (klass === "input" ? card.input
            : klass === "cacheWrite1h" ? (card.cacheWrite1h ?? card.cacheWrite)
                : card[klass]) || card.input;
        const { card, basis } = eventCard(key, (0, pricing_1.getPricing)(openclawDir)[key], when, rateOn);
        priceBasis ??= basis;
        const rate = rateOn(card);
        cost += part * rate * (0, pricing_1.tierMultiplier)((0, pricing_1.loadPricingTier)(openclawDir), key);
        if (floor)
            floorTokens += part;
    }
    return { cost: cost * sign, unpricedTokens, floorTokens, ...(priceBasis ? { priceBasis } : {}) };
}
//# sourceMappingURL=event-pricing.js.map