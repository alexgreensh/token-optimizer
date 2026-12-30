# OpenClaw reporting, checkpoint policy and host inputs

## Overview & Storage

Plugin files live under `<openclaw-home>/token-optimizer/` unless noted. The OpenClaw host owns the input files. The plugin reads them for context, model pricing and usage accounting.

| Store | Writer | Reader |
|---|---|---|
| `baseline-state.json` | `savings.ts` freezes a reporting baseline when eligible | Savings computation and dashboard |
| `session-history.json` | `savings.ts` merges current sessions into history | Savings baseline and `event-pricing.ts` |
| `compression-events.jsonl` | `telemetry.ts` appends compression events from tool and compaction processing and rewrites during startup pruning | Compression summary and savings report |
| `savings-events.jsonl` | `read-cache.ts` appends credits and debits on behalf of read caching, continuity and other callers | `savings.ts` aggregation and `continuity.ts` resume-credit lookup |
| `policy-state.json` | `checkpoint-policy.ts` writes capture and decision state within the session directory under the checkpoint root | Checkpoint policy when no in-memory state exists |
| `v5-features.json` | `v5-features.ts` writes toggle changes and version-specific welcome flags | Feature gates and welcome check |
| `sessions.json` | OpenClaw, per agent under `agents/<agent>/sessions/` | `session-parser.ts` aggregate-token fallback |
| `openclaw.json` | OpenClaw or user | `context-audit.ts` and `pricing.ts` |
| `openclaw.sqlite` | OpenClaw under `state/` | `session-sources.ts` reads the `agent_databases` registry |
| `openclaw-agent.sqlite` | OpenClaw per agent | `session-sources.ts` discovers standalone databases under `agents/<agent>/agent/` and reads session and transcript rows read-only |

## States

History is absent, readable, or unreadable. Each savings calculation can merge fresh sessions by ID, with fresh rows winning. A baseline is unbuilt until the first session's onboarding day and subsequent 30-day early window have elapsed and that early window contains at least 30 sessions. A readable version-2 baseline is reused.

Event streams are absent or appended, with malformed lines skipped by readers. Compression has a startup retention pass. Policy state is initialized from disk or defaults on a cache miss, then updated in memory and persisted at decision/capture boundaries. Toggle state loads stored values or defaults.

Host inputs are available, missing, or unreadable from the plugin's perspective. SQLite discovery supplements the registry with filesystem discovery. Legacy file-based sessions are still supported.

## Transitions

| From | Event | Guard | Action | To |
|---|---|---|---|---|
| Absent or readable history | Savings computation | Best-effort persistence | Sanitize stored rows, merge by ID, sort and publish | Readable history if publication succeeds |
| Unbuilt | Savings computation | Early window ended, at least 30 qualifying sessions | Compute and try to publish version 2 | Frozen on disk if publication succeeds |
| Frozen | Savings computation | Version 2 readable | Reuse baseline | Frozen |
| Absent or populated ledger | Credit, debit or compression event | Event qualifies and append succeeds | Append JSON line | Populated ledger |
| Compression ledger | Gateway startup | Rows exceed 90-day retention | Rewrite filtered rows via rename | Pruned ledger |
| Policy defaults or loaded state | Checkpoint decision or capture | Safe checkpoint path | Persist state beneath session checkpoint directory | Saved policy |
| Saved policy | Checkpoint cleanup | File mtime older than default 7 days | Unlink file | Absent policy file |
| Defaults or stored toggles | Set feature or mark welcome | Write succeeds | Replace JSON snapshot | Stored toggles |

## State Diagram

```mermaid
stateDiagram-v2
    [*] --> Unbuilt
    Unbuilt --> Unbuilt: "insufficient history or publication failed"
    Unbuilt --> Frozen: "eligible baseline published"
    Frozen --> Frozen: "read version 2"
    Frozen --> Unbuilt: "baseline missing, malformed or wrong version at next read"
```

```mermaid
stateDiagram-v2
    [*] --> AbsentPolicy
    AbsentPolicy --> SavedPolicy: "persist decision or capture"
    SavedPolicy --> SavedPolicy: "persist updated policy"
    SavedPolicy --> AbsentPolicy: "cleanup aged artifact"
```

## Invariants

- The registry and fallback discovery both find per-agent databases. See “discovers the agent database via the state registry” and “discovers the agent database by filesystem when the registry is missing” in `openclaw/src/session-parser-sqlite.test.ts`.
- A same-message-count compaction retry reuses its key and avoids re-enqueuing. See “retry of the same compaction (same messageCount) produces the same key and does not re-enqueue” in `openclaw/src/compaction-idempotency.test.ts`.
- Young-install savings reporting bases tracked days on the after-window span. See “young after-window: trackedDays is the after-window span, not install age” in `openclaw/src/savings.young-install.test.ts`.

## Crash Behavior at Each Write Step

History, baseline and feature updates serialize to temporary files, then rename. Interruption before rename can leave an older snapshot and a temporary file. Baseline computation can return a result even when publication fails. Compression prune likewise writes before replacing the old log. A failed or interrupted append can leave an absent or malformed row. Policy persistence opens the published file with truncation, so interruption can leave it incomplete and a later cache miss can initialize defaults.

## Concurrency Behavior

The policy cache is process-local and capped at 2,000 tracked sessions. History and toggles use read-modify-write without a cross-process lock, so concurrent updates can lose each other's changes. A prune copies across whatever was appended since it read the log, right before it swaps the file, and once more from the old file after it. One process prunes at a time, under the lock file `compression-events.jsonl.prune.lock`, which holds its process id; others skip it. The lock is never taken from a process that is alive. One left by a dead process is cleared after an hour and the next start prunes. **Known limit:** if two starts clear the same leftover while a third takes the lock, that lock can go too; the prune then notices right before its swap and stops, unless this happens in the very moment of the swap. A line written to the old file after the second copy is lost, as is one written during the swap if the process is killed there. On Windows, which cannot replace an open file, a line logged during the swap itself can still be lost (`openclaw/src/telemetry-prune.test.cjs`). Host SQLite databases are opened read-only. Host data can advance between separate discovery and reporting reads.

## Lifecycle Events

Gateway startup prunes compression telemetry at 90 days and checkpoint artifacts at 7 days. SessionEnd attempts a final checkpoint and dashboard regeneration, clears in-memory policy state and runs checkpoint cleanup. Compaction hooks use checkpoint policy and can record telemetry. No dedicated `/clear` or uninstall transition is implemented for these reporting files. Plugin updates can trigger recomputation if the saved baseline version is unsupported.

## Recovery

Later reporting merges available host sessions into history and recomputes a missing or invalid baseline when eligible. A missing or malformed policy file falls back to defaults on a cache miss. A missing registry falls back to per-agent filesystem discovery. A zero-token file transcript can fall back to session index aggregates. Readers skip malformed telemetry rows.

## Defects & Verification

Pruning the compression log used to drop an event another process logged meanwhile, and rewrote the log at every start even with nothing old in it. See `openclaw/src/telemetry-prune.test.cjs`. History and toggles still use a plain read and rewrite: a lost update there is a toggle or a history row that the next start or session writes again.
