/**
 * A user message is capped before it is kept for the checkpoint topic summary. The cap
 * used to come before redaction, so a secret straddling it was kept as a prefix no
 * pattern matches, and the checkpoint stored it. Invented secrets only.
 */
import { afterEach, expect, test } from "bun:test";
import { Database } from "bun:sqlite";
import { readdirSync } from "node:fs";
import { join } from "node:path";
import { TokenOptimizerPlugin } from "../index.js";
import { redactForCut } from "../util/redact.js";

let plugin: any;
afterEach(async () => { await plugin?.dispose?.(); plugin = null; });

function dbFiles(dir: string): string[] {
  const out: string[] = [];
  for (const e of readdirSync(dir, { withFileTypes: true })) {
    if (e.isDirectory()) out.push(...dbFiles(join(dir, e.name)));
    else if (e.name.endsWith(".db")) out.push(join(dir, e.name));
  }
  return out;
}

test("a secret straddling the message cap never reaches the checkpoint", async () => {
  const dir = `${process.env.TMPDIR || "/tmp"}/to-msg-cut-${crypto.randomUUID()}`;
  plugin = await TokenOptimizerPlugin(
    { directory: process.cwd(), project: { id: "msg-cut", worktree: process.cwd() } } as any,
    { dataDir: dir } as any,
  );
  const body = "Qz7wXv".repeat(6);
  // Whitespace collapses in the topic summary, so the cap's tail lands inside its 300 characters.
  const lead = "please review the deploy notes" + " ".repeat(960);
  const text = `${lead} sk-${body} and continue`;
  await plugin["chat.message"]({ sessionID: "msg-cut", model: { modelID: "claude-sonnet-4-5" } }, { parts: [{ type: "text", text }] });
  await plugin["experimental.session.compacting"]({ sessionID: "msg-cut" }, { context: [] });
  const files = dbFiles(dir);
  expect(files.length).toBeGreaterThan(0);
  let seen = 0;
  for (const f of files) {
    const db = new Database(f, { readonly: true });
    try {
      for (const r of db.query("SELECT content FROM checkpoints").all() as { content: string }[]) {
        seen++;
        expect(r.content).not.toContain("Qz7wXv");
      }
    } finally { db.close(); }
  }
  expect(seen).toBeGreaterThan(0);
});

test("redactForCut keeps the cap's text clean and redacts whole tokens", () => {
  const body = "Qz7wXv".repeat(6);
  const text = `${"a ".repeat(495)}sk-${body} tail`;
  expect(text.slice(0, 1000)).toContain("sk-Qz7w");
  const kept = redactForCut(text, 1000)!.slice(0, 1000);
  expect(kept).not.toContain("Qz7w");
  expect(kept).toContain("[REDACTED]");
  // Short text is just redacted.
  expect(redactForCut("hello", 1000)).toBe("hello");
});

test("redactForCut bounds a long line without a line end and never keeps a partial secret", () => {
  const body = "Qz7wXv".repeat(6);
  const pad = "word ".repeat(1400); // 7000 chars, edge is 7000 with limit 1000
  const text = `${pad}sk-${body}${"x".repeat(20000)}`;
  const kept = redactForCut(text, 1000)!;
  expect(kept.length).toBeLessThanOrEqual(13000);
  expect(kept).not.toContain("Qz7w");
  expect(kept.slice(0, 1000)).toBe(text.slice(0, 1000));
});
