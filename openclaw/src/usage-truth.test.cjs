"use strict";
const assert = require("node:assert/strict");
const { test } = require("node:test");
const fs = require("node:fs");
const Module = require("node:module");
const path = require("node:path");
const vm = require("node:vm");

function loadTs(entry) {
  try {
    return require("./test-source-loader.cjs").loadSource(entry);
  } catch (err) {
    if (err && err.code !== "MODULE_NOT_FOUND") throw err;
  }
  const cache = new Map();
  function load(filename) {
    if (cache.has(filename)) return cache.get(filename).exports;
    const mod = { exports: {} };
    cache.set(filename, mod);
    const nativeRequire = Module.createRequire(filename);
    const req = (spec) => {
      if (/^\.{1,2}\//.test(spec)) {
        const candidate = path.resolve(path.dirname(filename), spec.replace(/\.(?:js|ts)$/, "")) + ".ts";
        if (fs.existsSync(candidate)) return load(candidate);
      }
      return nativeRequire(spec);
    };
    const raw = fs.readFileSync(filename, "utf8");
    const stripped = Module.stripTypeScriptTypes(raw, { mode: "transform" });
    // Convert simple ESM exports/imports to CommonJS for Node built-in strip mode
    let cjs = stripped
      .replace(/^import\s+type\s+[\s\S]*?;\s*$/gm, "")
      .replace(/^export\s+type\s+[\s\S]*?;\s*$/gm, "")
      .replace(/^import\s+\*\s+as\s+(\w+)\s+from\s+["']([^"']+)["'];?/gm, 'const $1 = require("$2");')
      .replace(/^import\s+\{([^}]+)\}\s+from\s+["']([^"']+)["'];?/gm, (_, names, spec) => {
        const cleaned = names.replace(/\btype\s+/g, "").replace(/\bas\b/g, ":");
        return `const {${cleaned}} = require("${spec}");`;
      })
      .replace(/^import\s+(\w+)\s+from\s+["']([^"']+)["'];?/gm, 'const $1 = require("$2");')
      .replace(/^export\s+async\s+function\s+(\w+)/gm, "async function $1")
      .replace(/^export\s+function\s+(\w+)/gm, "function $1")
      .replace(/^export\s+(?:const|let|var)\s+(\w+)/gm, "const $1")
      .replace(/^export\s+\{([^}]+)\}\s+from\s+["']([^"']+)["'];?/gm, (_, names, spec) => {
        const cleaned = names.replace(/\btype\s+/g, "").replace(/\bas\b/g, ":");
        return `Object.assign(module.exports, (function(m){ return {${cleaned.split(",").map(s => s.trim()).filter(Boolean).map(p => { const [k, v] = p.split(":").map(x => x.trim()); return `${v || k}: m.${k}`; }).join(", ")}}; })(require("${spec}")));`;
      })
      .replace(/^export\s+\{([^}]+)\};?/gm, (_, names) => {
        const cleaned = names.replace(/\btype\s+/g, "").replace(/\bas\b/g, ":");
        return `Object.assign(module.exports, {${cleaned}});`;
      });
    const exportedNames = [];
    for (const m of stripped.matchAll(/^export\s+(?:async\s+)?(?:function|const|let|var)\s+(\w+)/gm)) {
      exportedNames.push(m[1]);
    }
    if (exportedNames.length) {
      cjs += "\nObject.assign(module.exports, { " + exportedNames.join(", ") + " });\n";
    }
    const fn = vm.runInThisContext(Module.wrap(cjs), { filename });
    fn.call(mod.exports, mod.exports, req, mod, filename, path.dirname(filename));
    return mod.exports;
  }
  return load(path.resolve(__dirname, entry));
}

const contextAudit = loadTs("context-audit.ts");
const wasteDetectors = loadTs("waste-detectors.ts");
const sessionParser = loadTs("session-parser.ts");

test("OpenClaw: empty history never classifies installed skills as unused", () => {
  const usageMap = contextAudit.getSkillUsageHistory([]);
  const findings = wasteDetectors.detectUnusedSkills(["deploy", "review", "release"], usageMap);
  assert.deepEqual(findings, []);
});

test("OpenClaw: opaque generic Skill tool protects skills from false unused", () => {
  const runs = [
    {
      system: "openclaw",
      sessionId: "s1",
      agentName: "main",
      project: "p",
      timestamp: new Date("2026-12-01T00:00:00Z"),
      durationSeconds: 10,
      tokens: { input: 100, output: 50, cacheRead: 0, cacheWrite: 0 },
      costUsd: 0.01,
      model: "sonnet",
      runType: "interactive",
      outcome: "success",
      messageCount: 2,
      toolsUsed: ["Skill", "Read"],
      sourcePath: "",
    },
  ];
  const usageMap = contextAudit.getSkillUsageHistory(runs);
  const findings = wasteDetectors.detectUnusedSkills(["deploy", "review"], usageMap);
  assert.deepEqual(findings, []);
});

test("OpenClaw: parser extracts actual skill name from generic Skill tool input", () => {
  const dir = fs.mkdtempSync(path.join(__dirname, "..", ".scratch-oc-usage-"));
  try {
    const jf = path.join(dir, "session.jsonl");
    const rows = [
      { type: "user", timestamp: "2026-12-10T10:00:00Z", message: { role: "user", content: "run deploy" } },
      {
        type: "assistant",
        timestamp: "2026-12-10T10:00:05Z",
        requestId: "r1",
        message: {
          model: "claude-sonnet-4-5",
          usage: { input_tokens: 100, output_tokens: 20 },
          content: [{ type: "tool_use", id: "t1", name: "Skill", input: { skill: "deploy" } }],
        },
      },
    ];
    fs.writeFileSync(jf, rows.map((r) => JSON.stringify(r)).join("\n") + "\n", "utf-8");
    const lines = rows.map((r) => JSON.stringify(r));
    const parsed = sessionParser.parseSessionLines(lines, "main", jf);
    assert.ok(parsed, "expected parsed session");
    const usageMap = contextAudit.getSkillUsageHistory([parsed]);
    assert.ok((usageMap.get("deploy") || 0) >= 1, "expected deploy skill extracted from Skill input");
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});
