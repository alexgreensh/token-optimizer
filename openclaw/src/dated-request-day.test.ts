import { expect, test } from "bun:test";
import * as fs from "fs";
import * as os from "os";
import * as path from "path";
import { calculateCost, utcDay } from "./pricing";
import { parseSession } from "./session-parser";

// Invented usage on the bundled gemini-4-argon cards: 100K input tokens cost
// 0.20 through 2026-11-30 UTC and 0.40 from 2026-12-01 UTC.
const tokens = { input: 100_000, output: 0, cacheRead: 0, cacheWrite: 0 };
const cost = (asOf?: Date | string | null) => calculateCost(tokens, "gemini-4-argon", undefined, undefined, asOf);

test("a request is priced on its UTC billing day, not the first ten characters", () => {
  expect(cost("2026-11-30T23:30:00-02:00")).toBeCloseTo(0.4, 9);
  expect(cost("2026-11-30T23:30:00-0200")).toBeCloseTo(0.4, 9);
  expect(cost("2026-12-01T01:30:00+03:00")).toBeCloseTo(0.2, 9);
  expect(cost("2026-11-30T23:30:00")).toBeCloseTo(0.2, 9); // no offset: UTC, as in Python
  expect(utcDay("2026-11-30T23:30:00-02:00")).toBe("2026-12-01");
});

test("past usage with no usable day takes the cheaper card; undefined is now", () => {
  const before = process.env.TOKEN_OPTIMIZER_PRICING_AS_OF;
  try {
    process.env.TOKEN_OPTIMIZER_PRICING_AS_OF = "2026-12-05";
    for (const asOf of [null, "", "not a date", new Date(NaN)]) expect(cost(asOf)).toBeCloseTo(0.2, 9);
    expect(cost(undefined)).toBeCloseTo(0.4, 9);
  } finally {
    if (before === undefined) delete process.env.TOKEN_OPTIMIZER_PRICING_AS_OF; else process.env.TOKEN_OPTIMIZER_PRICING_AS_OF = before;
  }
});

test("Claude and GPT costs ignore the day", () => {
  const big = { input: 123_456, output: 7_890, cacheRead: 50_000, cacheWrite: 10_000 };
  for (const model of ["claude-opus-4-7", "claude-sonnet-4-6", "gpt-5.5", "gpt-5.4-mini"]) {
    const now = calculateCost(big, model);
    expect(now).toBeGreaterThan(0);
    for (const asOf of [null, "garbage", "2026-11-30T23:30:00-02:00", "2026-06-01"]) {
      expect(calculateCost(big, model, undefined, undefined, asOf)).toBe(now);
    }
  }
});

function session(lines: object[]): string {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "to-dated-req-"));
  const file = path.join(dir, "s.jsonl");
  fs.writeFileSync(file, lines.map((l) => JSON.stringify(l)).join("\n") + "\n");
  return file;
}
const user = (timestamp?: string) => ({ type: "user", ...(timestamp ? { timestamp } : {}), message: { role: "user", content: "hi" } });
const reply = (id: string, timestamp?: string) => ({
  type: "assistant", requestId: id, ...(timestamp ? { timestamp } : {}),
  message: { role: "assistant", model: "gemini-4-argon", content: "ok", usage: { input_tokens: 100_000, output_tokens: 0 } },
});

test("each request keeps its own UTC day; an undated one is not given a neighbour's", () => {
  const before = process.env.TOKEN_OPTIMIZER_PRICING_AS_OF;
  try {
    process.env.TOKEN_OPTIMIZER_PRICING_AS_OF = "2026-12-05";
    const run = parseSession(session([user("2026-11-30T20:00:00Z"), reply("a", "2026-11-30T20:01:00Z"),
      user("2026-12-01T09:00:00Z"), reply("b", "2026-11-30T23:30:00-02:00")]), "agent")!;
    expect(run.costUsd).toBeCloseTo(0.6, 9);
    expect(run.priceBasis).toBe(undefined);
    // A later dated record must not lend its day to an undated request.
    const undated = parseSession(session([user("2026-12-02T09:00:00Z"), reply("c")]), "agent")!;
    expect(undated.costUsd).toBeCloseTo(0.2, 9);
    expect(undated.priceBasis!).toContain("cheaper");
  } finally {
    if (before === undefined) delete process.env.TOKEN_OPTIMIZER_PRICING_AS_OF; else process.env.TOKEN_OPTIMIZER_PRICING_AS_OF = before;
  }
});
