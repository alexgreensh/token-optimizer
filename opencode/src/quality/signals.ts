import type { SessionStore } from "../storage/session-store.js";
import { createHash } from "node:crypto";

const STALE_READ_DISTANCE_THRESHOLD = 120;
const BLOAT_THRESHOLD_CHARS = 4000;
const CHARS_PER_TOKEN = 4;

export interface StaleReadResult {
  count: number;
  estimatedWasteTokens: number;
}

export function detectStaleReads(store: SessionStore, limit: number): StaleReadResult {
  const reads = store.getRecentReads(limit);
  const writes = store.getRecentWrites(limit * 2);

  // The DB returns rows DESC by id. Group ascending by operation index so that
  // `laterWrites[0]` below is the FIRST write after a read, not the last.
  writes.sort((a, b) => a.idx - b.idx);

  const writesByPath = new Map<string, number[]>();
  for (const w of writes) {
    const arr = writesByPath.get(w.path) ?? [];
    arr.push(w.idx);
    writesByPath.set(w.path, arr);
  }

  const readsByPath = new Map<string, number[]>();
  for (const r of reads) {
    const arr = readsByPath.get(r.path) ?? [];
    arr.push(r.idx);
    readsByPath.set(r.path, arr);
  }

  let staleCount = 0;
  let wasteTokens = 0;
  const AVG_READ_TOKENS = 2000;

  for (const r of reads) {
    const pathWrites = writesByPath.get(r.path);
    if (!pathWrites || pathWrites.length === 0) continue;

    const priorWrites = pathWrites.filter((w) => w < r.idx);
    if (priorWrites.length > 0) {
      staleCount++;
      wasteTokens += AVG_READ_TOKENS;
      continue;
    }

    const laterWrites = pathWrites.filter((w) => w > r.idx);
    if (laterWrites.length === 0) continue;
    const firstLaterWrite = laterWrites[0];
    if (firstLaterWrite - r.idx > STALE_READ_DISTANCE_THRESHOLD) {
      const laterReads = (readsByPath.get(r.path) ?? []).filter((lr) => lr > r.idx);
      if (laterReads.length === 0) {
        staleCount++;
        wasteTokens += AVG_READ_TOKENS / 2;
      }
    }
  }

  return { count: staleCount, estimatedWasteTokens: wasteTokens };
}

export interface BloatedResultsResult {
  count: number;
  estimatedWasteTokens: number;
}

// A synthetic assistant row has no evidence of use. Match distinctive
// identifiers and quoted lines in subsequent tool inputs or completed replies.
// Keep bounded fingerprints in memory only, never the actual tool output.
const pending = new WeakMap<SessionStore, Map<number, Set<string>>>();
const cited = new WeakMap<SessionStore, Set<number>>();

function fingerprints(text: string): Set<string> {
  const hashes = new Set<string>();
  const sample = text.length <= 8192 ? text : text.slice(0, 4096) + "\n" + text.slice(-4096);
  for (const line of sample.split("\n")) {
    const trimmed = line.trim();
    if (trimmed.length >= 24 && trimmed.length <= 256) hashes.add(trimmed);
    for (const word of trimmed.match(/[\w./:-]{12,128}/g) ?? []) {
      if (/[0-9_./:-]/.test(word)) hashes.add(word);
      if (hashes.size >= 32) break;
    }
    if (hashes.size >= 32) break;
  }
  return new Set([...hashes].map(value => createHash("sha256").update(value).digest("hex")));
}

export function trackResult(store: SessionStore, idx: number, text: string): void {
  if (text.length < BLOAT_THRESHOLD_CHARS) return;
  const active = pending.get(store) ?? new Map<number, Set<string>>();
  for (const start of active.keys()) if (idx - start >= 10) active.delete(start);
  active.set(idx, fingerprints(text));
  pending.set(store, active);
}

export function referenceResult(store: SessionStore, idx: number, text: string): void {
  const active = pending.get(store);
  if (!active?.size || !text) return;
  const used = fingerprints(text);
  for (const [start, identifiers] of active) {
    if (idx > start + 10) {
      active.delete(start);
      continue;
    }
    if (idx <= start || ![...identifiers].some(key => used.has(key))) continue;
    active.delete(start);
    const hits = cited.get(store) ?? new Set<number>();
    hits.add(start);
    if (hits.size > 2000) hits.delete(hits.values().next().value!);
    cited.set(store, hits);
  }
}

export function resetReferences(store: SessionStore): void {
  pending.delete(store);
  cited.delete(store);
}

export function detectBloatedResults(store: SessionStore, limit: number): BloatedResultsResult {
  const results = store.getRecentToolResults(limit);

  let bloatedCount = 0;
  let wasteTokens = 0;

  for (const r of results) {
    if (r.result_size < BLOAT_THRESHOLD_CHARS) continue;

    if (!cited.get(store)?.has(r.idx)) {
      bloatedCount++;
      wasteTokens += Math.floor(r.result_size / CHARS_PER_TOKEN);
    }
  }

  return { count: bloatedCount, estimatedWasteTokens: wasteTokens };
}

export interface DecisionDensityResult {
  substantive: number;
  total: number;
  ratio: number;
}

export function computeDecisionDensity(store: SessionStore, windowSize: number): DecisionDensityResult {
  const messages = store.getRecentMessages(windowSize);
  const substantive = messages.filter((m) => m.is_substantive).length;
  const total = messages.length;
  const ratio = total > 0 ? substantive / total : 0;
  return { substantive, total, ratio };
}

export interface AgentEfficiencyResult {
  dispatches: number;
  efficiency: number;
}

export function computeAgentEfficiency(store: SessionStore, windowSize: number): AgentEfficiencyResult {
  const dispatches = store.getRecentAgentDispatches(windowSize);
  if (dispatches.length === 0) {
    return { dispatches: 0, efficiency: 0.8 };
  }

  const totalPrompt = dispatches.reduce((s, d) => s + d.prompt_size, 0);
  const totalResult = dispatches.reduce((s, d) => s + d.result_size, 0);
  if (totalPrompt <= 0) {
    return { dispatches: dispatches.length, efficiency: 0.8 };
  }
  const total = totalPrompt + totalResult;
  const efficiency = total > 0 ? totalResult / total : 0.5;

  return { dispatches: dispatches.length, efficiency };
}
