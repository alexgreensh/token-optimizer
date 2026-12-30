# Read Cache & Compaction Marker Cursor (`read-cache`)

## Overview & Storage
- **Owner modules**: `skills/token-optimizer/scripts/read_cache.py`, `skills/token-optimizer/scripts/reset_epoch.py`, `skills/token-optimizer/scripts/compact_markers.py`, `skills/token-optimizer/scripts/read_delivery.py`, `skills/token-optimizer/scripts/read_savings.py`, `skills/token-optimizer/scripts/delta_diff.py`, `skills/token-optimizer/scripts/_measure/trends.py` (`evaluate_cohort_tripwire`).
- **File path patterns**:
  - Per-session ledger: `<SNAPSHOT_DIR>/session-store/<sid>.db` (`file_reads`, `cached_content`, `session_meta._compact_scan_cursor`, `session_meta.reset_epoch`).
  - Subagent isolation: `<SNAPSHOT_DIR>/session-store/<sid>_<agent_hash>.db` (when `agent_id` present).
  - First-read cohort tripwire sidecar: `<SNAPSHOT_DIR>/cohort_tripwire.json` + `.cohort_tripwire.lock.lease`.
  - `.contextignore` in the project and in the home folder: up to 200 patterns each, so a long project list leaves the global one whole.
  - Decision log: `<SNAPSHOT_DIR>/read-cache/decisions/<sid>.jsonl`.
- **Writers**: `read_cache.handle_read`, `handle_invalidate`, `handle_clear_compacted`, `_check_escape_hatch`, `trends.evaluate_cohort_tripwire`.
- **Readers**: `read_cache.handle_read`, `_demoted_cohorts`, `read_delivery`.
- **Hooks touching it**: `PreToolUse:Read`, `PostToolUse:Edit|Write|MultiEdit|NotebookEdit`, `PreCompact` (`--clear`), `SessionStart` (`compact|clear` -> `--clear-compacted`), `CwdChanged` (`--clear`).

## States
### Per-File Entry (`file_reads` row)
1. `UNREAD`: No row in `file_reads` for `file_path`.
2. `PENDING_READ`: `PreToolUse:Read` staged a `pending_read` ticket (`[tool_use_id, offset, limit, stat_tuple]`) and allowed the host Read; waiting for `PostToolUse:Read` (`read_delivery.confirm_read`) to prove delivery.
3. `READ_IN_CONTEXT`: Confirmed row with `(mtime_ns, size_bytes, content_hash, ranges_seen, last_tool_use_id, revision, pending_read="", recovery="", consecutive_denials=0)`.
4. `CHANGED_STALE`: File on disk has different `mtime_ns`/`size_bytes`/`content_hash` than stored row.
5. `RECOVERY_PENDING`: Redundant unchanged read denied in `soft_block`/`block` mode (`redundant_block`, `structure_map`, or `codemap_outline`); `recovery` stores `[feature, net, cost]` and `consecutive_denials` increments. The very next Read sees `post_delta_full_read_required == True`, transitions to `PENDING_READ` as `full_retry`, and `confirm_read` reconciles the debit once and clears `recovery` + `consecutive_denials`.
6. `ESCAPED`: Defense-in-depth fallback (`_check_escape_hatch`) when a non-recovery row reaches `consecutive_denials >= MAX_CONSECUTIVE_DENIALS` (3); resets `consecutive_denials=0` and allows full read.
7. `INVALIDATED`: Post-edit `handle_invalidate` cleared `ranges_seen`/unchanged-file `recovery` (or refreshed `cached_content` under `_invalidate_epoch`), while preserving a `delta_read` recovery across edits.
8. `RESET_CLEARED`: Context reset (`/clear`, compaction, `CwdChanged`) deleted all `file_reads` rows and bumped `reset_epoch`.

### Mode Configuration (`READ_CACHE_MODES`)
- `shadow` -> `warn` -> `soft_block` (default) -> `block` (resolved from `TOKEN_OPTIMIZER_READ_CACHE` / `config.json`).

### Cohort Tripwire Sidecar (`cohort_tripwire.json`)
- `ABSENT` (no cohorts demoted) | `VALID_DEMOTED` (set of demoted cohorts) | `CORRUPT` (`_AllCohortsDemoted`, fail-closed demotes every cohort).

## Transitions

| From | Event / Trigger | Guard | Action | To |
|---|---|---|---|---|
| `UNREAD` | `PreToolUse:Read` | File readable, not contextignored | Allow read, stage `pending_read` via guarded `upsert_file_entry(..., expected_reset_epoch)` | `PENDING_READ` |
| Any | `PreToolUse:Read` / `PostToolUse:Read` from a Code Mode script | `hook_state_markers.is_script_call` (`tool_use_id` starts `repl_` or `toolu_cc_`), after `.contextignore` | Allow, write no row, stage no ticket; the result is dropped before any handler | Unchanged |
| `PENDING_READ` | `PostToolUse:Read` | `read_delivery.confirm_read`, matching `tool_use_id` & delivered bytes | Commit `ranges_seen`/`content_hash`, clear `pending_read`, reconcile any `recovery` debit, cache redacted content | `READ_IN_CONTEXT` |
| `READ_IN_CONTEXT` | Double-fired `PreToolUse:Read` | Same `tool_use_id == last_tool_use_id` | Allow idempotently (never deny the user's own read) | `READ_IN_CONTEXT` |
| `READ_IN_CONTEXT` | `PreToolUse:Read` unchanged | `mode in {soft_block, block}`, `recovery == ""`, `consecutive_denials < 2` | Increment `consecutive_denials`, set `recovery=[feature, net, cost]`, guarded upsert, deny (+ optional structure/codemap) | `RECOVERY_PENDING` |
| `RECOVERY_PENDING` | `PreToolUse:Read` unchanged | `post_delta_full_read_required(entry) == True` | Allow immediate `full_retry`, stage `pending_read` | `PENDING_READ` |
| `READ_IN_CONTEXT` | `PreToolUse:Read` unchanged | Non-recovery row with `consecutive_denials + 1 >= MAX_CONSECUTIVE_DENIALS` (3) | Reset `consecutive_denials=0`, guarded upsert, allow read | `ESCAPED` |
| `READ_IN_CONTEXT` | `PreToolUse:Read` changed file | `mtime_ns`/`content_hash` differs | Serve delta (sets `recovery`/`delta_debit_tokens`) or allow full read (`PENDING_READ`) | `RECOVERY_PENDING` / `PENDING_READ` |
| `READ_IN_CONTEXT` | `PostToolUse:Edit/Write/...` | `read_evidence.edit_explains`: the stored copy plus this edit equals the file on disk | Clear `ranges_seen`/unchanged `recovery`, refresh snapshot under `_invalidate_epoch` | `INVALIDATED` |
| `READ_IN_CONTEXT` | `PostToolUse:Edit/Write/...` | Anything else on disk (a formatter ran, edit text missing) | Same, but delete the stored copy, so the next Read is whole and not a diff | `INVALIDATED` |
| `READ_IN_CONTEXT` / `RECOVERY_PENDING` | `PreToolUse:Read` | `read_evidence.rewound`: a later prompt hangs off a row older than the stored result | `reset_context_state()`, then treat as a first read | `RESET_CLEARED` -> `PENDING_READ` |
| Any | `PreCompact` / `CwdChanged` / `SessionStart(compact\|clear)` / `_scan_for_compaction` positive | Reset executes | `reset_context_state()` deletes `file_reads` + `cached_content`, bumps `reset_epoch` | `RESET_CLEARED` |

## State Diagram

```mermaid
stateDiagram-v2
    [*] --> UNREAD
    UNREAD --> PENDING_READ: "PreToolUse:Read [stage pending_read]"
    PENDING_READ --> READ_IN_CONTEXT: "PostToolUse:Read [confirm_read]"
    READ_IN_CONTEXT --> READ_IN_CONTEXT: "same tool_use_id [idempotent allow]"
    READ_IN_CONTEXT --> RECOVERY_PENDING: "unchanged reread [deny + set recovery]"
    RECOVERY_PENDING --> PENDING_READ: "next Read [full_retry allow]"
    READ_IN_CONTEXT --> ESCAPED: "non-recovery denials == 3 [escape hatch]"
    ESCAPED --> PENDING_READ: "next read"
    READ_IN_CONTEXT --> INVALIDATED: "PostToolUse:Edit/Write [invalidate]"
    INVALIDATED --> PENDING_READ: "PreToolUse:Read"
    READ_IN_CONTEXT --> RESET_CLEARED: "/clear or compaction or CwdChanged"
    RECOVERY_PENDING --> RESET_CLEARED: "/clear or compaction"
    RESET_CLEARED --> PENDING_READ: "first read after reset"
```

## Invariants
- **I-RC1 (Every `file_reads` writer is epoch-guarded)**: All production `upsert_file_entry` calls in `read_cache.py` pass `expected_reset_epoch` (verified on first read, reread, escape hatch, and post-edit invalidate).
- **I-RC2 (Double-fire idempotency)**: Replaying `PreToolUse:Read` with the same `tool_use_id` allows the read instead of treating it as a redundant re-read.
- **I-RC3 (Escape hatch persistence)**: `consecutive_denials` is persisted in `file_reads`, so across fresh hook processes a loop escapes after `MAX_CONSECUTIVE_DENIALS` (3) denials.
- **I-RC4 (Compaction scan safety)**: If `_scan_for_compaction` hits its 15 ms time bound before EOF (`pos + len(carry) < size`), it returns `None`, signaling the caller not to trust cached entries as still in context; cursor updates happen only AFTER `reset()`.
- **I-RC5 (Redaction before storage)**: `cached_content` stores only `_redact_for_storage(text)` (fail-closed `None` if redactor unavailable).
- **I-RC6 (Fail-closed cohort tripwire)**: A corrupt `cohort_tripwire.json` resolves to `_AllCohortsDemoted` so first-read active substitution disables safely.
- **I-RC8 (Credit ceiling)**: A refused or shortened Read is credited with at most what the host would have returned (25,000 tokens; nothing above 256 KB), and an ignored file once per session.
- **I-RC9 (Outlines never mislead)**: An outline whose braces do not balance is not served, and one that was cut says how many entries are missing.
- **I-RC7 (Subagent isolation)**: Subagents (`agent_id` present) read/write an agent-scoped store so clearing a subagent never wipes the main agent's ledger.
- **I-RC10 (Hosts pass the edit text)**: A host adapter must hand over the edit's own text (`old_string`/`new_string` or `content`). Without it no edit can be explained and every read after an edit is a whole file: safe, but the saving is gone.

- **I-RC11 (Scripts are not the model)**: A Read made by a Code Mode script never counts as "in context" and is never refused as a repeat, on the short and the long hook route. An Edit made by a script still invalidates the row.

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
- **D10 (FIXED)**: `reset_epoch.bump_reset_epoch` now heals corrupted `reset_epoch` values to a strictly higher monotonic nanosecond floor instead of rolling back to `1`.
