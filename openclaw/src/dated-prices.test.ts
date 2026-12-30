import { expect, test } from "bun:test";
import { calculateCost } from "./pricing";

// 100K tokens per class: 0.1 * (input + output + cache read) per-MTok rate.
// Through Nov 30: 0.1 * (2 + 10 + 0.1) = 1.21. From Dec 1: 0.1 * (4 + 20 + 0.2) = 2.42.
const tokens = { input: 100_000, output: 100_000, cacheRead: 100_000, cacheWrite: 0 };
for (const model of ["gemini-4-argon", "gemini-4-carbon"]) {
  test(`${model} is priced at the card in force on the usage day`, () => {
    expect(calculateCost(tokens, model, undefined, undefined, "2026-11-30T23:59:59Z")).toBeCloseTo(1.21, 9);
    expect(calculateCost(tokens, model, undefined, undefined, new Date("2026-12-01T00:00:00Z"))).toBeCloseTo(2.42, 9);
  });
}

import * as fs from "fs";
import * as os from "os";
import * as path from "path";
import { priceSavingsEvent } from "./event-pricing";
import { readSavingsEventsByCategory } from "./savings";

const dir = () => fs.mkdtempSync(path.join(os.tmpdir(), "to-dated-"));
const price = (when?: unknown, klass?: any) => priceSavingsEvent(1e6, "tool_archive", { model: "gemini-4-argon" }, dir(), klass, when);
test("a past saving keeps the card of its own day, whatever the clock says", () => {
  const before = process.env.TOKEN_OPTIMIZER_PRICING_AS_OF;
  try {
    for (const clock of ["2026-11-30", "2026-12-01", "2027-06-01"]) {
      process.env.TOKEN_OPTIMIZER_PRICING_AS_OF = clock;
      for (const [when, input, output, read] of [["2026-11-30T12:00:00Z", 2, 10, 0.1], ["2026-12-01T12:00:00Z", 4, 20, 0.2]] as const) {
        expect(price(when, "input").cost).toBeCloseTo(input, 9);
        expect(price(when, "output").cost).toBeCloseTo(output, 9);
        expect(price(when, "cacheRead").cost).toBeCloseTo(read, 9);
        expect("priceBasis" in price(when, "input")).toBe(false);
      }
      // No usable day: the cheaper card, and the basis says so.
      for (const when of [undefined, null, "", "not a date", 5]) {
        expect(price(when, "input").cost).toBeCloseTo(2, 9);
        expect(price(when, "input").priceBasis).toContain("cheaper");
      }
    }
  } finally {
    if (before === undefined) delete process.env.TOKEN_OPTIMIZER_PRICING_AS_OF; else process.env.TOKEN_OPTIMIZER_PRICING_AS_OF = before;
  }
});
test("gpt-5.6-sol keeps the price of its own day, for short and long prompts", () => {
  const long = { input: 1_000_000, output: 100_000, cacheRead: 0, cacheWrite: 0 };
  for (const model of ["gpt-5.6-sol", "gpt-5.6"]) {
    // Short, 100K per class. Promo: 0.1 * (4 + 20 + 0.4). Standard: 0.1 * (5 + 30 + 0.5).
    // Long, 1M in and 100K out. Promo: 8 + 0.1 * 30. Standard: 10 + 0.1 * 45.
    for (const [day, short, over] of [["2026-08-20", 3.55, 14.5], ["2026-08-21", 2.44, 11], ["2026-11-30", 2.44, 11], ["2026-12-01", 3.55, 14.5]] as const) {
      expect(calculateCost(tokens, model, undefined, undefined, day)).toBeCloseTo(short, 9);
      expect(calculateCost(long, model, undefined, undefined, day)).toBeCloseTo(over, 9);
    }
    expect(calculateCost(long, model, undefined, undefined, null)).toBeCloseTo(11, 9);
  }
});
test("events of a model with no dated step ignore the day", () => {
  for (const model of ["claude-opus-5-5", "claude-sonnet-4-5", "gpt-5.4", "gpt-5.6-terra"]) {
    const at = (when?: unknown) => JSON.stringify(priceSavingsEvent(1e6, "tool_archive", { model }, dir(), "input", when));
    for (const when of ["2026-11-30T00:00:00Z", "2026-12-01T00:00:00Z", "garbage"]) expect(at(when)).toBe(at());
  }
});
test("the ledger reader prices each uncosted row on its own day", () => {
  const root = dir();
  const write = (rows: string[]) => {
    fs.mkdirSync(path.join(root, "token-optimizer"), { recursive: true });
    fs.writeFileSync(path.join(root, "token-optimizer", "savings-events.jsonl"), rows.map((timestamp, i) =>
      JSON.stringify({ timestamp, event_type: "tool_archive", tokens_saved: 1e6, session_id: "s" + i, model: "gemini-4-argon", token_class: "input", detail: "d" + i })).join("\n") + "\n");
  };
  write(["2026-11-30T12:00:00Z", "2026-12-01T12:00:00Z"]);
  expect(readSavingsEventsByCategory(root).totalCostSavedUsd).toBeCloseTo(6, 9);
  expect(readSavingsEventsByCategory(root).priceBasis).toBe(undefined);
  write(["not a date"]);
  expect(readSavingsEventsByCategory(root).totalCostSavedUsd).toBeCloseTo(2, 9);
  expect(readSavingsEventsByCategory(root).priceBasis!).toContain("cheaper");
});
