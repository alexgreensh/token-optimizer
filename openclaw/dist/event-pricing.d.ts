import { ModelPricing } from "./pricing";
export declare function resolvePricedModel(model: string, openclawDir: string): string | null;
export declare const UNKNOWN_DAY_BASIS = "day unknown: priced at the cheaper of the model's dated cards";
/** The card in force on the day a past event happened. With no usable day, the
 * cheaper of the model's dated cards, and the basis says so. A user's own rate wins. */
export declare function eventCard(key: string, card: ModelPricing, when: unknown): {
    card: ModelPricing;
    basis?: string;
};
/** Billing class a savings event's avoided tokens would have been charged at. */
export type SavingsEventClass = "input" | "output" | "cacheRead" | "cacheWrite" | "cacheWrite1h";
export declare function savingsEventClass(value: unknown): SavingsEventClass | undefined;
type SessionEvidence = {
    sessionId?: string;
    model?: string;
    modelTokenBuckets?: Record<string, {
        input?: number;
        output?: number;
        cacheRead?: number;
        cacheWrite?: number;
    }>;
};
export declare function loadSavingsSessions(openclawDir: string): Map<string, SessionEvidence>;
export declare function priceSavingsEvent(tokens: number, eventType: string, session: SessionEvidence | undefined, openclawDir: string, tokenClass?: SavingsEventClass, when?: unknown): {
    cost: number;
    unpricedTokens: number;
    floorTokens: number;
    priceBasis?: string;
};
export {};
//# sourceMappingURL=event-pricing.d.ts.map