/**
 * Regression test for the OpenClaw nested-role session format.
 *
 * OpenClaw writes conversation lines as { type: "message", message: { role } }
 * with the role NESTED, plus type:"session"/"compaction"/"reset" markers
 * (verified against openclaw/skills/session-logs/SKILL.md, whose own jq recipe
 * filters on `.message.role`). The parser previously read a top-level
 * type:"user"/"assistant" (the Claude-Code shape), so every OpenClaw line
 * missed the gate, messageCount stayed 0, parseSession returned null, and the
 * audit reported 0 sessions across an entire OpenClaw install.
 *
 * These tests are load-bearing: before normalizedType(), every "parses the
 * OpenClaw format" assertion below returned null / [] / 0. They also pin the
 * legacy Claude-Code top-level-type path so the fix stays backward compatible.
 */
import { test, expect, beforeEach, afterEach } from "bun:test";
import * as fs from "fs";
import * as path from "path";
import * as os from "os";

import {
  parseSession,
  parseSessionTurns,
  extractCostlyPrompts,
} from "./session-parser";
import { GENERATED_PRICING } from "./prices.generated";

let dir: string;

beforeEach(() => {
  dir = fs.mkdtempSync(path.join(os.tmpdir(), "oc-parser-"));
});

afterEach(() => {
  fs.rmSync(dir, { recursive: true, force: true });
});

function writeSession(name: string, lines: unknown[]): string {
  const p = path.join(dir, name);
  fs.writeFileSync(p, lines.map((l) => JSON.stringify(l)).join("\n") + "\n");
  return p;
}

// Real OpenClaw transcript: a session header, a nested-role user turn, and a
// nested-role assistant turn carrying usage under message.usage.
const OPENCLAW_LINES: unknown[] = [
  { type: "session", id: "sess-1", cwd: "/tmp/proj", timestamp: "2026-08-01T10:00:00.000Z", version: "2026.6.6" },
  {
    type: "message",
    timestamp: "2026-08-01T10:00:01.000Z",
    id: "m1",
    parentId: "sess-1",
    message: { role: "user", content: [{ type: "text", text: "Refactor the auth module for me please" }] },
  },
  {
    type: "message",
    timestamp: "2026-08-01T10:00:05.000Z",
    id: "m2",
    parentId: "m1",
    message: {
      role: "assistant",
      model: "claude-opus-4-8",
      content: [{ type: "text", text: "Done. Here is the refactor with tests and a summary of the changes." }],
      usage: { inputTokens: 4200, outputTokens: 900, cacheReadInputTokens: 1500 },
    },
  },
];

test("parseSession reads the OpenClaw nested-role format (regression)", () => {
  const p = writeSession("sess-1.jsonl", OPENCLAW_LINES);
  const run = parseSession(p, "agent-a", dir);

  // Pre-fix this was null (messageCount stayed 0 -> early return).
  expect(run).not.toBeNull();
  expect(run!.system).toBe("openclaw");
  expect(run!.messageCount).toBe(2); // the session header must NOT count
  expect(run!.tokens.input).toBe(4200);
  expect(run!.tokens.output).toBe(900);
  expect(run!.tokens.cacheRead).toBe(1500);
});

test("non-message marker lines (session/compaction/reset) are not counted as turns", () => {
  const p = writeSession("sess-markers.jsonl", [
    { type: "session", id: "s", timestamp: "2026-08-01T10:00:00.000Z" },
    { type: "compaction", firstKeptEntryId: "m1", timestamp: "2026-08-01T10:00:02.000Z" },
    { type: "reset", firstKeptEntryId: "m1", timestamp: "2026-08-01T10:00:03.000Z" },
    ...OPENCLAW_LINES.slice(1), // the two real messages
  ]);
  const run = parseSession(p, "agent-a", dir);
  expect(run).not.toBeNull();
  expect(run!.messageCount).toBe(2);
});

test("parseSessionTurns pairs a user->assistant turn from the nested-role format", () => {
  const p = writeSession("sess-1.jsonl", OPENCLAW_LINES);
  const turns = parseSessionTurns(p, dir);
  // Pre-fix this was [] (no record matched the user/assistant gate).
  expect(turns.length).toBeGreaterThanOrEqual(1);
  const withOutput = turns.find((t) => t.outputTokens > 0);
  expect(withOutput).toBeDefined();
  expect(withOutput!.outputTokens).toBe(900);
});

test("extractCostlyPrompts surfaces the nested-role user prompt text", () => {
  const p = writeSession("sess-1.jsonl", OPENCLAW_LINES);
  const prompts = extractCostlyPrompts(p, 5, dir);
  // Pre-fix this was [] (the user gate never matched).
  expect(prompts.length).toBeGreaterThanOrEqual(1);
  expect(prompts[0].text).toContain("Refactor the auth module");
});

test("legacy Claude-Code top-level-type sessions still parse (backward compat)", () => {
  const legacy: unknown[] = [
    {
      type: "user",
      timestamp: "2026-08-01T10:00:01.000Z",
      message: { role: "user", content: [{ type: "text", text: "hello there" }] },
    },
    {
      type: "assistant",
      timestamp: "2026-08-01T10:00:05.000Z",
      message: {
        role: "assistant",
        model: "claude-opus-4-8",
        content: [{ type: "text", text: "Hi! How can I help with your project today?" }],
        usage: { inputTokens: 300, outputTokens: 120 },
      },
    },
  ];
  const p = writeSession("legacy.jsonl", legacy);
  const run = parseSession(p, "agent-a", dir);
  expect(run).not.toBeNull();
  expect(run!.messageCount).toBe(2);
  expect(run!.tokens.output).toBe(120);
});

test("a generation priced unlike its family (Opus 5.5) is billed at its own card", () => {
  // Pre-fix the parser priced every turn by family name ("opus"), so the
  // generation card never applied and Opus 5.5 was billed as Opus 5.
  const lines = OPENCLAW_LINES.map((l) => JSON.parse(JSON.stringify(l)));
  (lines[2] as { message: { model: string } }).message.model = "claude-opus-5-5";
  const p = writeSession("sess-opus55.jsonl", lines);
  const run = parseSession(p, "agent-a", dir);
  const card = GENERATED_PRICING["opus-5-5"];
  const expected = 4200 * card.input + 900 * card.output + 1500 * card.cacheRead;
  expect(card.input).not.toBe(GENERATED_PRICING["opus"].input);
  expect(run!.costUsd).toBeCloseTo(expected, 9);
});

test("streamed chunks that carry only a message id count as one request", () => {
  const chunk = (outputTokens: number) => ({
    type: "assistant",
    timestamp: "2026-08-01T10:00:05.000Z",
    message: {
      id: "msg_abc",
      role: "assistant",
      model: "claude-opus-4-8",
      content: [{ type: "text", text: "Working on it now." }],
      usage: { input_tokens: 1000, output_tokens: outputTokens },
    },
  });
  const p = writeSession("sdk.jsonl", [
    {
      type: "user",
      timestamp: "2026-08-01T10:00:01.000Z",
      message: { role: "user", content: "Refactor the auth module for me please" },
    },
    chunk(100),
    chunk(250),
    chunk(400),
  ]);
  const run = parseSession(p, "agent-a", dir);
  expect(run).not.toBeNull();
  expect(run!.tokens.input).toBe(1000);
  expect(run!.tokens.output).toBe(400);
});

test.each([
  ['native fields and informational totals',
    { input: 73, output: 19, cacheRead: 121, cacheWrite: 7, contextUsage: { promptTokens: 201, totalTokens: 220 }, totalTokens: 220 },
    { input: 73, output: 19, cacheRead: 121, cacheWrite: 7 }, 73],
  ['legacy names win when both schemas appear',
    { inputTokens: 0, input: 71, output_tokens: 4, output: 72, cache_read_input_tokens: 5, cacheRead: 73, cacheCreationInputTokens: 6, cacheWrite: 74 },
    { input: 0, output: 4, cacheRead: 5, cacheWrite: 6 }, 0],
  ['legacy inclusive prompt and TTL cache fields',
    { input_tokens: 100, output_tokens: 18, prompt_tokens_details: { cached_tokens: 40 }, cache_creation: { ephemeral_1h_input_tokens: 7, ephemeral_5m_input_tokens: 2 } },
    { input: 60, output: 18, cacheRead: 40, cacheWrite: 9 }, 100],
  ['native input is already without the cache, prompt details do not reduce it',
    { input: 100, output: 18, cacheRead: 40, cacheWrite: 0, prompt_tokens_details: { cached_tokens: 40 } },
    { input: 100, output: 18, cacheRead: 40, cacheWrite: 0 }, 100],
  ['native zero read wins over inclusive prompt details',
    { input: '23', output: -1, cacheRead: 0, cacheWrite: 'bad', prompt_tokens_details: { cached_tokens: 9 } },
    { input: 23, output: 0, cacheRead: 0, cacheWrite: 0 }, 23],
] as const)('usage works in JSONL session and turn views: %s', (_name, usage, tokens, promptTokens) => {
  const assistant = OPENCLAW_LINES[2] as { message: Record<string, unknown> };
  const p = writeSession('usage.jsonl', [...OPENCLAW_LINES.slice(0, 2), { ...assistant, message: { ...assistant.message, usage } }]);
  const run = parseSession(p, 'main', dir)!;
  const [turn] = parseSessionTurns(p, dir);
  expect(run.tokens).toEqual(tokens);
  expect([turn.inputTokens, turn.outputTokens, turn.cacheRead, turn.cacheCreation]).toEqual([promptTokens, tokens.output, tokens.cacheRead, tokens.cacheWrite]);
  expect(run.costUsd).toBeGreaterThan(0);
  expect(turn.costUsd).toBeCloseTo(run.costUsd, 10);
  expect(Object.hasOwn(turn, "freshInput")).toBe(false);
  const [prompt] = extractCostlyPrompts(p, 1, dir);
  expect(prompt.freshInput).toBe(tokens.input);
  expect(prompt.tokensIn).toBe(tokens.input + tokens.cacheRead + tokens.cacheWrite);
});

test('the one-hour part of a native cache write is priced at its own rate', () => {
  const assistant = OPENCLAW_LINES[2] as { message: Record<string, unknown> };
  const cost = (usage: Record<string, unknown>) => parseSession(writeSession('ttl.jsonl', [...OPENCLAW_LINES.slice(0, 2),
    { ...assistant, message: { ...assistant.message, model: 'claude-opus-5-5', usage } }]), 'main', dir)!.costUsd;
  const base = { input: 0, output: 0, cacheRead: 0, cacheWrite: 1000 };
  // $5 for five minutes, $8 for an hour, per million tokens.
  expect(cost(base)).toBeCloseTo(0.005, 8);
  expect(cost({ ...base, cacheWrite1h: 1000 })).toBeCloseTo(0.008, 8);
  expect(cost({ ...base, cacheWrite1h: 400, cacheWrite5m: 600 })).toBeCloseTo(0.0062, 8);
});
