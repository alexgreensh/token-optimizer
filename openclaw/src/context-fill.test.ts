/** Context fill comes from the last request, not from the sum of all requests. */
import { test, expect } from "bun:test";
import { parseSessionLines } from "./session-parser";
import { buildRuntimeSnapshot } from "./checkpoint-policy";
import { contextWindowForModel, scoreSessionQuality } from "./quality";

const MODEL = "gpt-5.2";
const WINDOW = contextWindowForModel(MODEL);
type Usage = Record<string, number>;

function session(usages: Usage[]) {
  const lines: unknown[] = [{ type: "session", id: "s", timestamp: "2026-12-20T10:00:00.000Z" }];
  usages.forEach((usage, i) => {
    const timestamp = new Date(Date.UTC(2026, 11, 20, 10, 0, i)).toISOString();
    lines.push({ type: "message", timestamp, message: { role: "user", content: `step ${i}` } });
    lines.push({ type: "message", timestamp, message: { role: "assistant", model: MODEL, content: [], usage } });
  });
  return parseSessionLines(lines.map((l) => JSON.stringify(l)), "s", "/tmp/s.jsonl", "main")!;
}
const repeat = (n: number, usage: Usage) => Array.from({ length: n }, () => usage);
const fill = (usages: Usage[]) => buildRuntimeSnapshot(session(usages)).fillPct;

test("many small requests do not fill the context", () => {
  const run = session(repeat(40, { input: 20_000, output: 100, cacheRead: 0, cacheWrite: 0 }));
  expect(run.tokens.input).toBe(800_000);
  expect(buildRuntimeSnapshot(run).fillPct).toBeCloseTo((20_000 / WINDOW) * 100, 6);
  const summed = scoreSessionQuality({ ...run, lastPromptTokens: undefined }).score;
  expect(scoreSessionQuality(run).score).toBeGreaterThan(summed);
});

test("cached parts of the last prompt count, a smaller last prompt lowers the fill", () => {
  const big = { input: 1_000, output: 10, cacheRead: 150_000, cacheWrite: 9_000 };
  expect(fill([big])).toBeCloseTo((160_000 / WINDOW) * 100, 6);
  expect(fill([big, { input: 30_000, output: 10, cacheRead: 0, cacheWrite: 0 }])).toBeCloseTo((30_000 / WINDOW) * 100, 6);
});

test("a failed request with zeros keeps the last known fill", () => {
  const ok = { input: 40_000, output: 10, cacheRead: 0, cacheWrite: 0 };
  expect(fill([ok, { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 }])).toBeCloseTo((40_000 / WINDOW) * 100, 6);
});

test("sessions with the older names keep their fill", () => {
  const run = session(repeat(3, { input_tokens: 20_000, output_tokens: 10 }));
  expect(run.lastPromptTokens).toBe(undefined);
  expect(buildRuntimeSnapshot(run).fillPct).toBeCloseTo((60_000 / WINDOW) * 100, 6);
});
