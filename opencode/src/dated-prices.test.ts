import { expect, test } from "bun:test";
import { knownModelRate } from "./pricing.js";

for (const model of ["gemini-4-argon", "gemini-4-carbon"]) {
  test(`${model} is priced at the card in force on the usage day`, () => {
    for (const [day, input, output, cacheRead] of [["2026-11-30", 2, 10, 0.1], ["2026-12-01", 4, 20, 0.2]] as const) {
      expect(knownModelRate(model, "input", day)! * 1e6).toBeCloseTo(input, 9);
      expect(knownModelRate(model, "output", day)! * 1e6).toBeCloseTo(output, 9);
      expect(knownModelRate(model, "cacheRead", day)! * 1e6).toBeCloseTo(cacheRead, 9);
    }
  });
}

import { savedEventRate } from "./pricing.js";

test("a past saving keeps the card of its own day; no day takes the cheaper card", () => {
  const before = process.env.TOKEN_OPTIMIZER_PRICING_AS_OF;
  try {
    for (const clock of ["2026-11-30", "2026-12-01", "2027-06-01"]) {
      process.env.TOKEN_OPTIMIZER_PRICING_AS_OF = clock;
      const rate = (when?: string | null) => savedEventRate("gemini-4-argon", "input", when);
      expect(rate("2026-11-30T12:00:00Z").rate! * 1e6).toBeCloseTo(2, 9);
      expect(rate("2026-12-01T12:00:00Z").rate! * 1e6).toBeCloseTo(4, 9);
      expect(rate("2026-11-30T12:00:00Z").basis).toBe(undefined);
      for (const when of [undefined, null, "", "not a date"]) {
        expect(rate(when).rate! * 1e6).toBeCloseTo(2, 9);
        expect(rate(when).basis!).toContain("cheaper");
      }
    }
  } finally {
    if (before === undefined) delete process.env.TOKEN_OPTIMIZER_PRICING_AS_OF; else process.env.TOKEN_OPTIMIZER_PRICING_AS_OF = before;
  }
});
test("Claude and GPT rates ignore the day", () => {
  for (const model of ["claude-opus-5-5", "gpt-5.4"]) {
    for (const when of ["2026-11-30", "2026-12-01", "x", undefined]) {
      expect(savedEventRate(model, "input", when)).toEqual({ rate: knownModelRate(model, "input") });
    }
  }
});
