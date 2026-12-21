# Read Cache & Compaction Marker Cursor (`read-cache`)

## Overview & Storage
- **Owner modules**: `skills/token-optimizer/scripts/read_cache.py`, `skills/token-optimizer/scripts/reset_epoch.py`, `skills/token-optimizer/scripts/compact_markers.py`, `skills/token-optimizer/scripts/read_delivery.py`, `skills/token-optimizer/scripts/read_savings.py`, `skills/token-optimizer/scripts/delta_diff.py`, `skills/token-optimizer/scripts/_measure/trends.py` (`evaluate_cohort_tripwire`).
- **File path patterns**:
  - Per-session ledger: `<SNAPSHOT_DIR>/session-store/<sid>.db` (`file_reads`, `cached_content`, `session_meta._compact_scan_cursor`, `session_meta.reset_epoch`).
  - Subagent isolation: `<SNAPSHOT_DIR>/session-store/<sid>_<agent_hash>.db` (when `agent_id` present).
  - First-read cohort tripwire sidecar: `<SNAPSHOT_DIR>/cohort_tripwire.json` + `.cohort_tripwire.lock.lease`.
  - Decision log: `<SNAPSHOT_DIR>/read-cache/decisions/<sid>.jsonl`.
- **Writers**: `read_cache.handle_read`, `handle_invalidate`, `handle_clear_compacted`, `_check_escape_hatch`, `trends.evaluate_cohort_tripwire`.
- **Readers**: `read_cache.handle_read`, `_demoted_cohorts`, `read_delivery`.
- **Hooks touching it**: `PreToolUse:Read`, `PostToolUse:Edit|Write|MultiEdit|NotebookEdit`, `PreCompact` (`--clear`), `SessionStart` (`compact|clear` -> `--clear-compacted`), `CwdChanged` (`--clear`).

## States
### Per-File Entry (`file_reads` row)
1. `UNREAD`: No row in `file_reads` for `file_path`.
2. `READ_IN_CONTEXT`: Row exists with `(mtime_ns, size_bytes, content_hash, ranges_seen, last_tool_use_id, revision, consecutive_denials=0)`.
3. `CHANGED_STALE`: File on disk has different `mtime_ns`/`size_bytes`/`content_hash` than stored row.
4. `DENIED_STREAK`: Redundant unchanged read denied in `soft_block`/`block` mode; `consecutive_denials` incremented (`1 .. MAX_CONSECUTIVE_DENIALS - 1`).
5. `ESCAPED`: `consecutive_denials` reached `MAX_CONSECUTIVE_DENIALS` (3); resets `consecutive_denials=0` and replacement state, allows full read.
6. `INVALIDATED`: Post-edit `handle_invalidate` either deleted the row (or refreshed it under `_invalidate_epoch`).
7. `RESET_CLEARED`: Context reset (`/clear`, compaction, `CwdChanged`) deleted all `file_reads` rows and bumped `reset_epoch`.

### Mode Configuration (`READ_CACHE_MODES`)
- `shadow` -> `warn` -> `soft_block` (default) -> `block` (resolved from `TOKEN_OPTIMIZER_READ_CACHE` / `config.json`).

### Cohort Tripwire Sidecar (`cohort_tripwire.json`)
- `ABSENT` (no cohorts demoted) | `VALID_DEMOTED` (set of demoted cohorts) | `CORRUPT` (`_AllCohortsDemoted`, fail-closed demotes every cohort).

## Transitions

| From | Event / Trigger | Guard | Action | To |
|---|---|---|---|---|
| `UNREAD` | `PreToolUse:Read` | File readable, not contextignored | Allow read, guarded `upsert_file_entry(..., expected_reset_epoch)` | `READ_IN_CONTEXT` |
| `READ_IN_CONTEXT` | Double-fired `PreToolUse:Read` | Same `tool_use_id == last_tool_use_id` | Allow idempotently (never deny the user's own first read) | `READ_IN_CONTEXT` |
| `READ_IN_CONTEXT` | `PreToolUse:Read` unchanged | `mode == soft_block`, eligible structure map, `consecutive_denials < 2` | Increment `consecutive_denials`, guarded upsert, deny + inject structure map | `DENIED_STREAK` |
| `DENIED_STREAK` | `PreToolUse:Read` unchanged | `consecutive_denials + 1 >= MAX_CONSECUTIVE_DENIALS` (3) | Reset `consecutive_denials=0`, guarded upsert, allow read | `ESCAPED` |
| `READ_IN_CONTEXT` | `PreToolUse:Read` changed file | `mtime_ns`/`content_hash` differs | Serve delta (if enabled & eligible) or allow full read, guarded upsert | `READ_IN_CONTEXT` |
| `READ_IN_CONTEXT` | `PostToolUse:Edit/Write/...` | `handle_invalidate` | Delete or refresh entry under snapshotted `_invalidate_epoch` | `INVALIDATED` / `READ_IN_CONTEXT` |
| Any | `PreCompact` / `CwdChanged` / `SessionStart(compact\|clear)` / `_scan_for_compaction` positive | Reset executes | `reset_context_state()` deletes `file_reads` + `cached_content`, bumps `reset_epoch` | `RESET_CLEARED` |

## State Diagram

```mermaid
stateDiagram-v2
    [*] --> UNREAD
    UNREAD --> READ_IN_CONTEXT: "PreToolUse:Read [allow + guarded upsert]"
    READ_IN_CONTEXT --> READ_IN_CONTEXT: "same tool_use_id [idempotent allow] or edit refresh"
    READ_IN_CONTEXT --> DENIED_STREAK: "unchanged reread [soft_block/block, denials < 3]"
    DENIED_STREAK --> DENIED_STREAK: "unchanged reread [denials < 3]"
    DENIED_STREAK --> ESCAPED: "denials == 3 [escape hatch allow]"
    ESCAPED --> READ_IN_CONTEXT: "next read"
    READ_IN_CONTEXT --> INVALIDATED: "PostToolUse:Edit/Write [invalidate]"
    INVALIDATED --> READ_IN_CONTEXT: "PreToolUse:Read"
    READ_IN_CONTEXT --> RESET_CLEARED: "/clear or compaction or CwdChanged"
    DENIED_STREAK --> RESET_CLEARED: "/clear or compaction"
    RESET_CLEARED --> READ_IN_CONTEXT: "first read after reset"
```

## Invariants
- **I-RC1 (Every `file_reads` writer is epoch-guarded)**: All production `upsert_file_entry` calls in `read_cache.py` pass `expected_reset_epoch` (verified on first read, reread, escape hatch, and post-edit invalidate).
- **I-RC2 (Double-fire idempotency)**: Replaying `PreToolUse:Read` with the same `tool_use_id` allows the read instead of treating it as a redundant re-read.
- **I-RC3 (Escape hatch persistence)**: `consecutive_denials` is persisted in `file_reads`, so across fresh hook processes a loop escapes after `MAX_CONSECUTIVE_DENIALS` (3) denials.
- **I-RC4 (Compaction scan safety)**: If `_scan_for_compaction` hits its 15 ms time bound before EOF (`pos + len(carry) < size`), it returns `None`, signaling the caller not to trust cached entries as still in context; cursor updates happen only AFTER `reset()`.
- **I-RC5 (Redaction before storage)**: `cached_content` stores only `_redact_for_storage(text)` (fail-closed `None` if redactor unavailable).
- **I-RC6 (Fail-closed cohort tripwire)**: A corrupt `cohort_tripwire.json` resolves to `_AllCohortsDemoted` so first-read active substitution disables safely.
- **I-RC7 (Subagent isolation)**: Subagents (`agent_id` present) read/write an agent-scoped store so clearing a subagent never wipes the main agent's ledger.

## Crash Behavior at Each Write Step
1. **Crash during `upsert_file_entry`**: Single `BEGIN IMMEDIATE` transaction rolls back; prior row (or absence) stays intact.
2. **Crash during `_scan_for_compaction` after `reset()`, before `set_meta(cursor)`**: Next Read rescans the boundary and runs `reset()` idempotently (safe order: reset first, cursor second).
3. **Crash during `handle_clear_compacted` when DB is locked**: Writes a `.retry` deferred reset marker in `<sid>.resets/` and emits a loud stderr failure even under `--quiet` (never silent exit-0 on failure).

## Concurrency Behavior
- **Two sessions**: Separate per-session SQLite DBs.
- **Two hooks in one session**: `file_reads` writes check both `reset_epoch` and `revision` inside `BEGIN IMMEDIATE`, preventing stale writers from overwriting newer decisions or resurrecting pre-reset rows.

## Lifecycle Events
- **`/clear`**: `SessionStart(source=clear)` runs `--clear-compacted` (5s timeout, clears `file_reads`/`cached_content`, bumps `reset_epoch`).
- **Compaction**: `PreCompact` runs `--clear`, `SessionStart(source=compact)` runs `--clear-compacted`, and `_scan_for_compaction` catches silent microcompaction and Context Editing evictions.
- **`SessionEnd`**: Store preserved until age cleanup (`cleanup_old_stores`).
- **`uninstall`**: Preserved by `cleanup`; purged on full data wipe.

## Recovery
Explicit `python3 read_cache.py --clear` resets the session ledger cleanly. Deleting `<sid>.db` returns all files to `UNREAD` (fail-open: first read is always allowed).

## Defects & Verification
- Verified by [test_state_machine_read_cache.py](../../tests/test_state_machine_read_cache.py).
- Note: Inherits `reset_epoch` corruption ABA rollback (**D10** in [DEFECTS.md](DEFECTS.md)).
