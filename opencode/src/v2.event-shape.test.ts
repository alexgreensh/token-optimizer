import { describe, expect, test } from "bun:test";
import { Database } from "bun:sqlite";
import { setupV2 } from "./v2.js";

function ctxFor(dir: string) {
  const hooks = new Map<string, (e: any) => Promise<void> | void>();
  const events: any[] = [];
  let wake: (() => void) | undefined;
  const controller = {
    emit(event: any) { events.push(event); wake?.(); },
    async *iterator(signal?: AbortSignal) {
      signal?.addEventListener("abort", () => wake?.());
      while (!signal?.aborted) {
        if (!events.length) await new Promise<void>((resolve) => { wake = resolve; });
        wake = undefined;
        while (events.length && !signal?.aborted) yield events.shift();
      }
    },
  };
  const ctx: any = {
    location: { directory: process.cwd(), project: { id: "test", canonical: process.cwd(), directory: process.cwd() } },
    options: { dataDir: dir },
    tool: { transform: async (fn: any) => { fn({ add: () => {} }); return { dispose: async () => {} }; }, hook: async (n: string, f: any) => { hooks.set(`tool.${n}`, f); return { dispose: async () => {} }; } },
    shell: { hook: async (n: string, f: any) => { hooks.set(`shell.${n}`, f); return { dispose: async () => {} }; } },
    session: { hook: async (n: string, f: any) => { hooks.set(`session.${n}`, f); return { dispose: async () => {} }; } },
    event: { subscribe: (o?: { signal?: AbortSignal }) => controller.iterator(o?.signal) },
  };
  return { ctx, hooks, controller };
}

describe("V2 events as OpenCode 2.x sends them", () => {
  test("a step ended event carries created, not timestamp, and the model comes from the session", async () => {
    const dir = `${process.env.TMPDIR || "/tmp"}/to-repro405-${crypto.randomUUID()}`;
    const { ctx, controller } = ctxFor(dir);
    const cleanup = await setupV2(ctx);
    const sid = "ses_repro";
    const created = Date.UTC(2026, 11, 29, 12, 51, 47);
    controller.emit({ id: "c1", created, type: "session.created", data: { sessionID: sid, projectID: "p", slug: "s", version: "2.7.0", model: { id: "hy4-fable", providerID: "prov" } } });
    controller.emit({ id: "s1", created: created + 1000, type: "session.step.ended", data: { sessionID: sid, assistantMessageID: "m1", finish: "stop", cost: 0.5, tokens: { input: 100, output: 20, cache: { read: 5, write: 0 } } } });
    controller.emit({ id: "i1", created: created + 2000, type: "session.idle", data: { sessionID: sid } });
    await new Promise((r) => setTimeout(r, 60));
    await cleanup?.();
    const db = new Database(`${dir}/trends.db`, { readonly: true });
    const row = db.query("SELECT model, daily_usage_json, model_token_buckets FROM session_log WHERE session_id = ?").get(sid) as any;
    db.close();
    expect(row).toBeTruthy();
    expect(JSON.parse(row.daily_usage_json)).toHaveProperty("2026-12-29");
    expect(Object.keys(JSON.parse(row.daily_usage_json)["2026-12-29"] ?? {})).toEqual(["hy4-fable"]);
  });
  test("a host that still sends timestamp keeps dating its usage", async () => {
    const dir = `${process.env.TMPDIR || "/tmp"}/to-event-shape-${crypto.randomUUID()}`;
    const { ctx, controller } = ctxFor(dir);
    const cleanup = await setupV2(ctx);
    const sid = "ses_legacy_shape";
    controller.emit({ id: "c1", created: Date.UTC(2026, 11, 28, 8, 0, 0), type: "session.created", data: { sessionID: sid, projectID: "p", slug: "s", version: "2.0.18", model: { providerID: "prov", modelID: "old-model" } } });
    controller.emit({ id: "s1", timestamp: Date.UTC(2026, 11, 28, 9, 0, 0), type: "session.step.ended", data: { sessionID: sid, assistantMessageID: "m1", cost: 0.1, tokens: { input: 10, output: 1 } } });
    controller.emit({ id: "i1", created: Date.UTC(2026, 11, 28, 10, 0, 0), type: "session.idle", data: { sessionID: sid } });
    await new Promise((r) => setTimeout(r, 60));
    await cleanup?.();
    const db = new Database(`${dir}/trends.db`, { readonly: true });
    const row = db.query("SELECT daily_usage_json FROM session_log WHERE session_id = ?").get(sid) as any;
    db.close();
    expect(Object.keys(JSON.parse(row.daily_usage_json))).toEqual(["2026-12-28"]);
  });

  test("a model chosen mid-session re-keys later usage", async () => {
    const dir = `${process.env.TMPDIR || "/tmp"}/to-event-shape-${crypto.randomUUID()}`;
    const { ctx, controller } = ctxFor(dir);
    const cleanup = await setupV2(ctx);
    const sid = "ses_model_switch";
    const created = Date.UTC(2026, 11, 29, 7, 0, 0);
    controller.emit({ id: "c1", created, type: "session.created", data: { sessionID: sid, projectID: "p", slug: "s", version: "2.7.0" } });
    controller.emit({ id: "m1", created: created + 1000, type: "session.model.selected", data: { sessionID: sid, model: { id: "second-model", providerID: "prov" } } });
    controller.emit({ id: "s1", created: created + 2000, type: "session.step.ended", data: { sessionID: sid, assistantMessageID: "m1", cost: 0.2, tokens: { input: 5, output: 2 } } });
    controller.emit({ id: "i1", created: created + 3000, type: "session.idle", data: { sessionID: sid } });
    await new Promise((r) => setTimeout(r, 60));
    await cleanup?.();
    const db = new Database(`${dir}/trends.db`, { readonly: true });
    const row = db.query("SELECT daily_usage_json FROM session_log WHERE session_id = ?").get(sid) as any;
    db.close();
    expect(Object.keys(JSON.parse(row.daily_usage_json)["2026-12-29"] ?? {})).toEqual(["second-model"]);
  });

  // OpenCode's published ModelRef is `{ id, providerID }`. #406 reports `modelID`, so both must work.
  test("the model named as modelID is read too", async () => {
    expect(await modelsBilled({ created: { providerID: "prov", modelID: "reported-shape" } })).toEqual(["reported-shape"]);
  });

  test("a plugin that starts mid-session takes the model from the request", async () => {
    expect(await modelsBilled({ request: { id: "ran-on-this", providerID: "prov" } })).toEqual(["ran-on-this"]);
  });

  test("a model picked for the next request does not re-key the step that already ran", async () => {
    expect(await modelsBilled({
      created: { id: "first", providerID: "prov" }, request: { id: "ran-on-this", providerID: "prov" },
      selected: { id: "next", providerID: "prov" },
    })).toEqual(["ran-on-this"]);
  });
});

test("a compaction is billed to the model it names, under either field name", async () => {
  for (const model of [{ id: "ran-it" }, { modelID: "ran-it" }]) {
    const dir = `${process.env.TMPDIR || "/tmp"}/to-event-shape-${crypto.randomUUID()}`;
    const { ctx, controller } = ctxFor(dir);
    const cleanup = await setupV2(ctx);
    const created = Date.UTC(2026, 11, 29, 7, 0, 0);
    controller.emit({ id: "c1", created, type: "session.created", data: { sessionID: "ses_c", model: { id: "chat" } } });
    controller.emit({ id: "e1", created, type: "session.compaction.ended", data: { sessionID: "ses_c", model, cost: 0.2, tokens: { input: 5, output: 2 } } });
    controller.emit({ id: "i1", created, type: "session.idle", data: { sessionID: "ses_c" } });
    await new Promise((r) => setTimeout(r, 60));
    await cleanup?.();
    const db = new Database(`${dir}/trends.db`, { readonly: true });
    const row = db.query("SELECT daily_usage_json FROM session_log WHERE session_id = ?").get("ses_c") as any;
    db.close();
    expect(Object.keys(JSON.parse(row.daily_usage_json)["2026-12-29"] ?? {})).toEqual(["ran-it"]);
  }
});

/** Run one session with these model sources and return the models its usage was stored under. */
async function modelsBilled(from: { created?: object; request?: object; selected?: object }): Promise<string[]> {
  const dir = `${process.env.TMPDIR || "/tmp"}/to-event-shape-${crypto.randomUUID()}`;
  const { ctx, hooks, controller } = ctxFor(dir);
  const cleanup = await setupV2(ctx);
  const sid = "ses_sources";
  const created = Date.UTC(2026, 11, 29, 7, 0, 0);
  if (from.request) await hooks.get("session.context")!({ sessionID: sid, model: from.request, system: [], messages: [] });
  if (from.created) controller.emit({ id: "c1", created, type: "session.created", data: { sessionID: sid, model: from.created } });
  if (from.selected) controller.emit({ id: "m1", created, type: "session.model.selected", data: { sessionID: sid, model: from.selected } });
  controller.emit({ id: "s1", created, type: "session.step.ended", data: { sessionID: sid, assistantMessageID: "m1", cost: 0.2, tokens: { input: 5, output: 2 } } });
  controller.emit({ id: "i1", created, type: "session.idle", data: { sessionID: sid } });
  await new Promise((r) => setTimeout(r, 60));
  await cleanup?.();
  const db = new Database(`${dir}/trends.db`, { readonly: true });
  const row = db.query("SELECT daily_usage_json FROM session_log WHERE session_id = ?").get(sid) as any;
  db.close();
  return Object.keys(JSON.parse(row.daily_usage_json)["2026-12-29"] ?? {});
}
