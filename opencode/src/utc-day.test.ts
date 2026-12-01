/**
 * One UTC billing day for a request stamp: the same table Python and OpenClaw read
 * (tests/fixtures/utc_day_stamps.json, invented stamps). OpenCode used to slice the
 * first ten characters (no offset applied) or Date.parse (rolls 2026-02-30 to March).
 */
import { expect, test } from "bun:test";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { datedCard, knownModelRate, savedEventRate, UNKNOWN_DAY_BASIS, utcDay } from "./pricing.js";
import { DEFAULT_PRICING } from "./pricing.js";
import { GENERATED_DATED_PRICING } from "./prices.generated.js";

const TABLE: [string, string | null][] = JSON.parse(
  readFileSync(join(import.meta.dir, "..", "..", "tests", "fixtures", "utc_day_stamps.json"), "utf8"),
).stamps;

test("the shared stamp table names the same UTC day in OpenCode", () => {
  expect(TABLE.length).toBeGreaterThan(20);
  const wrong = TABLE.filter(([stamp, day]) => utcDay(stamp) !== day).map(([stamp, day]) => [stamp, day, utcDay(stamp)]);
  expect(wrong).toEqual([]);
});

test("utcDay reads a Date and refuses what is not a string", () => {
  expect(utcDay(new Date(Date.UTC(2026, 10, 30, 23, 30)))).toBe("2026-11-30");
  expect(utcDay(new Date(NaN))).toBeNull();
  expect(utcDay(null)).toBeNull();
});

// gemini-4-argon steps from a 2/10/0.1 card to 4/20/0.2 on 2026-12-01 (UTC).
const BEFORE_STEP = GENERATED_DATED_PRICING["gemini-4-argon"][0].card;

test("a saved event is priced on its UTC day, offset applied, for every stamp in the table", () => {
  const before = process.env.TOKEN_OPTIMIZER_PRICING_AS_OF;
  try {
    for (const clock of ["2026-11-30", "2026-12-15"]) {
      process.env.TOKEN_OPTIMIZER_PRICING_AS_OF = clock;
      for (const [stamp, day] of TABLE) {
        const got = savedEventRate("gemini-4-argon", "input", stamp);
        if (day === null) {
          expect(got).toEqual({ rate: BEFORE_STEP.input, basis: UNKNOWN_DAY_BASIS });
        } else {
          const want = day < "2026-12-01" ? BEFORE_STEP.input : DEFAULT_PRICING["gemini-4-argon"].input;
          expect([stamp, got]).toEqual([stamp, { rate: want }]);
        }
        expect(knownModelRate("gemini-4-argon", "output", stamp))
          .toBe(day !== null && day >= "2026-12-01" ? DEFAULT_PRICING["gemini-4-argon"].output : BEFORE_STEP.output);
      }
    }
  } finally {
    if (before === undefined) delete process.env.TOKEN_OPTIMIZER_PRICING_AS_OF; else process.env.TOKEN_OPTIMIZER_PRICING_AS_OF = before;
  }
});

test("local evening before the step, past midnight UTC, takes the new card", () => {
  // 23:30 at -02:00 on 30 Nov is 01:30 UTC on 1 Dec.
  expect(savedEventRate("gemini-4-argon", "input", "2026-11-30T23:30:00-02:00")).toEqual({ rate: DEFAULT_PRICING["gemini-4-argon"].input });
  // 00:30 at +02:00 on 1 Dec is 22:30 UTC on 30 Nov.
  expect(savedEventRate("gemini-4-argon", "input", "2026-12-01T00:30:00+02:00")).toEqual({ rate: BEFORE_STEP.input });
});

test("with no usable day, the card the request's own token mix costs least on", () => {
  const cards = { old: { input: 3, output: 1, cacheRead: 0, cacheWrite: 0 }, cur: { input: 1, output: 3, cacheRead: 0, cacheWrite: 0 } };
  const saved = GENERATED_DATED_PRICING["zz-invented"];
  const savedDefault = DEFAULT_PRICING["zz-invented"];
  GENERATED_DATED_PRICING["zz-invented"] = [{ before: "2026-12-01", card: cards.old }];
  DEFAULT_PRICING["zz-invented"] = cards.cur;
  try {
    const mixCost = (input: number, output: number) => (c: typeof cards.old) => input * c.input + output * c.output;
    expect(datedCard("zz-invented", "garbage", mixCost(10, 1))).toBe(cards.cur);
    expect(datedCard("zz-invented", null, mixCost(1, 10))).toBe(cards.old);
    expect(datedCard("zz-invented", "2026-11-30T23:30:00-02:00")).toBeNull();
    expect(datedCard("zz-invented", "2026-11-30T12:00:00Z")).toBe(cards.old);
  } finally {
    if (saved === undefined) delete GENERATED_DATED_PRICING["zz-invented"]; else GENERATED_DATED_PRICING["zz-invented"] = saved;
    if (savedDefault === undefined) delete DEFAULT_PRICING["zz-invented"]; else DEFAULT_PRICING["zz-invented"] = savedDefault;
  }
});
