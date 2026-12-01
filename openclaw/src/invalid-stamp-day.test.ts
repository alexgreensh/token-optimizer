import { expect, test } from "bun:test";
import { calculateCost, utcDay } from "./pricing";

// H7: an offset-free stamp is validated whole, as one with an offset is. An impossible clock
// names no day, so past usage takes the cheaper card. Invented usage on the bundled
// gemini-4-argon cards: 100K input tokens cost 0.20 through 2026-11-30 UTC, 0.40 from 2026-12-01.
const tokens = { input: 100_000, output: 0, cacheRead: 0, cacheWrite: 0 };
const cost = (asOf: string) => calculateCost(tokens, "gemini-4-argon", undefined, undefined, asOf);
const BAD = ["2026-12-01T24:00", "2026-12-01T23:60:00", "2026-12-01T23:59:60", "2026-12-01Tnoon", "2026-12-01T12:00:00 UTC", "2026-12-01x"];

test("an offset-free stamp with an impossible clock names no day and takes the cheaper card", () => {
  for (const stamp of BAD) expect([stamp, utcDay(stamp)]).toEqual([stamp, null]);
  for (const stamp of BAD) expect(cost(stamp)).toBeCloseTo(0.2, 9);
});

test("valid offset-free stamps keep their day", () => {
  expect(utcDay("2026-12-01T00:00")).toBe("2026-12-01");
  expect(utcDay("2026-12-01 23:59:59.123456")).toBe("2026-12-01");
  expect(utcDay("2026-12-01T23")).toBe("2026-12-01");
  expect(cost("2026-12-01T00:00")).toBeCloseTo(0.4, 9);
});
