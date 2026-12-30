import type { ModelPricing } from "./pricing.js";
export declare const GENERATED_PRICING: Record<string, ModelPricing>;
export declare const GENERATED_OPENAI_LONG_CONTEXT_PRICING: Record<string, ModelPricing>;
export declare const GENERATED_GEMINI_LONG_CONTEXT_PRICING: Record<string, ModelPricing>;
export declare const GENERATED_ANTHROPIC_LONG_CONTEXT_PRICING: Record<string, ModelPricing>;
export declare const GENERATED_DATED_PRICING: Record<string, {
    before: string;
    card: ModelPricing;
    longContext?: ModelPricing;
}[]>;
//# sourceMappingURL=prices.generated.d.ts.map