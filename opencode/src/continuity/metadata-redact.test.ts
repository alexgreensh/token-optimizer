/**
 * Checkpoint metadata is redacted before it is cut or persisted.
 *
 * - Cold-resume-lean printed an 8-char cut of the session id; a token cut to 8
 *   chars matches no pattern, so the cut leaked a raw prefix.
 * - captureCheckpoint wrote `trigger` and the session id raw into the
 *   checkpoint content and row (the sanitizer strips punctuation, not secrets).
 * Clean values come back exactly as before.
 *
 * Secrets are assembled at runtime (push protection scans test files).
 */
import { test, expect, afterEach } from "bun:test";
import { mkdirSync, rmSync } from "fs";
import { join } from "path";
import { SessionStore } from "../storage/session-store.js";
import { captureCheckpoint } from "../compaction/checkpoint.js";
import { buildLeanResumeContext, type CheckpointRow } from "./resume-lean.js";

const SECRET = ["ghp_", "K".repeat(10), "7".repeat(26)].join("");

function row(sessionId: string): CheckpointRow {
  return {
    session_id: sessionId, trigger: "compaction", mode: "general", quality_score: null,
    fill_pct: null, active_files: "[]", decisions: "[]", content: "# Checkpoint: compaction",
    created_at: Date.UTC(2026, 0, 2) / 1000, dbPath: "/tmp/demo.db",
  };
}

test("cold-resume-lean session label is redacted before the 8-char cut", () => {
  const out = buildLeanResumeContext(row(SECRET), SECRET);
  expect(out).not.toContain(SECRET.slice(0, 8));
  expect(out).not.toContain("KKKKKKKK");
});

test("clean cold-resume-lean session label is unchanged", () => {
  const out = buildLeanResumeContext(row("ses_demo1234abcd"), "ses_demo1234abcd");
  expect(out).toContain("(session ses_demo, 2026-01-02):");
});

const dirs: string[] = [];
afterEach(() => {
  for (const d of dirs.splice(0)) rmSync(d, { recursive: true, force: true });
});
function store(id: string): SessionStore {
  const d = join(import.meta.dir, `.test-tmp-${process.pid}-${Math.random().toString(36).slice(2, 8)}`);
  mkdirSync(d, { recursive: true });
  dirs.push(d);
  return new SessionStore(d, id);
}

test("checkpoint row and content redact trigger and session id", () => {
  const s = store("sess-meta");
  try {
    captureCheckpoint(s, SECRET, `stop ${SECRET}`, "general", 80, 0.5, []);
    const r = s.connect().query("SELECT session_id, trigger, content FROM checkpoints").get() as
      { session_id: string; trigger: string; content: string };
    for (const v of [r.session_id, r.trigger, r.content]) expect(v).not.toContain("KKKKKKKKKK");
  } finally {
    s.close();
  }
});

test("clean checkpoint content is byte for byte as before", () => {
  const s = store("sess-clean");
  try {
    const cp = captureCheckpoint(s, "ses_clean01", "compaction", "general", 80, 0.5, []);
    expect(cp.content).toBe(
      "# Checkpoint: compaction\nSession: ses_clean01\nMode: general\nQuality: 80/100\nFill: 50%\n\n## Active Files",
    );
    const r = s.connect().query("SELECT session_id, trigger FROM checkpoints").get() as
      { session_id: string; trigger: string };
    expect(r).toEqual({ session_id: "ses_clean01", trigger: "compaction" });
  } finally {
    s.close();
  }
});

test("a session id with punctuation in its secret is redacted before the sanitizer", () => {
  const s = store("sess-punct");
  try {
    const body = "Qz7w".repeat(6);
    const cp = captureCheckpoint(s, `https://user:${body}@host.example`, "compaction", "general", 80, 0.5, []);
    expect(cp.content).not.toContain("Qz7w");
  } finally {
    s.close();
  }
});
