# Per-Session SQLite Store & Durable Event Spool (`session-store`)

## Overview & Storage
- **Owner modules**: `skills/token-optimizer/scripts/session_store.py`, `skills/token-optimizer/scripts/session_store_guard.py`, `skills/token-optimizer/scripts/_measure/session_store_spool.py`, `skills/token-optimizer/scripts/activity_tracker.py`.
- **File path patterns**:
  - Per-session SQLite DB: `<SNAPSHOT_DIR>/session-store/<sid>.db` (+ `-wal`, `-shm`, chmod 0o600).
  - Spool directory: `<SNAPSHOT_DIR>/session-store/<sid>.spool/` (chmod 0o700).
  - Spool ticket states on disk: `<32hex>.<pid>.writing` -> `<32hex>.pending` (or `<32hex>.deferred` when `hint_serves` has `reset_epoch=None`).
  - SQLite tables: `file_reads`, `tool_outputs`, `tool_outputs_fts` (external-content FTS5 mirror), `command_outputs`, `command_run_streaks`, `cached_content`, `session_meta`, `context_intel_events`, `activity_log`, `hint_serves`, `spool_receipts`.
  - SQLite's connection-local `temp` schema holds `temp._fts5_probe` during capability detection.
  - `hook_state_markers` serializes generation updates with `.capture.gen.lock` for capture publish and clear, `.edit.gen.lock` for edit publication, and `.reset.gen.lock` for reset publication.
- **Writers**: `SessionStore.*`, `session_store_spool.enqueue/drain`, `read_cache`, `context_intel`, `thrash_guard`, `archive_result`.
- **Readers**: `read_cache`, `thrash_guard`, `continuity`, `session_store_spool.hint_epoch`, `drain_for_read`, `drain_collect`.
- **Hooks touching it**: `PreToolUse:Read`, `PostToolUse`, `PreCompact`, `SessionStart`, `Stop`, `SessionEnd`.

## States
### Session DB Lifecycle
1. `ABSENT`: `<sid>.db` does not exist.
2. `INITIALIZED_V2`: WAL mode, `synchronous=NORMAL`, `session_meta._schema_version = '2'`, all columns migrated, FTS5 external-content mirror + triggers active (or LIKE fallback if SQLite lacks FTS5).
3. `SIZE_CAPPED`: DB file exceeds `MAX_DB_SIZE_BYTES` (50 MiB); `_is_over_size_cap()` refuses new shadow writes.
4. `CLEANED`: `cleanup_old_stores` deletes DBs older than retention age.

### Spool Event Lifecycle (`session_store_spool.py`)
1. `WRITING`: `<event_id>.<pid>.writing` created via `O_WRONLY|O_CREAT|O_EXCL` (0o600), JSON payload written + `fsync` (for non-deferred, non-index-only events).
2. `PENDING`: Atomically renamed via `os.replace` to `<event_id>.pending`. Ready for `drain()`.
3. `DEFERRED_NO_EPOCH`: `hint_serves` event where `hint_epoch()` returned `None`; renamed to `<event_id>.deferred` (never drained into wrong epoch).
4. `APPLIED_PENDING_UNLINK`: `BEGIN IMMEDIATE` inserted `event_id` into `spool_receipts`, applied row mutation, and `COMMIT` succeeded, but `.pending` file is not yet unlinked.
5. `DRAINED`: `.pending` file unlinked and receipt swept by `_sweep_stranded_receipts`.
6. `ORPHAN_WRITING`: Writer died before `os.replace`; `_cleanup_interrupted` unlinks `.writing` files older than 24h whose PID is dead (`owner_is_gone`).

## Transitions

| From | Event / Trigger | Guard | Action | To |
|---|---|---|---|---|
| `ABSENT` | `SessionStore(sid)._connect()` | Valid `sid` (`^[a-zA-Z0-9_-]+$`), else random `fallback-<12hex>` | Open WAL DB, run `_init_schema()`, `apply_deferred_resets()` | `INITIALIZED_V2` |
| `INITIALIZED_V2` | `enqueue(store, data)` | `reset_epoch` available (or non-`hint_serves`) | `O_EXCL` `.writing`, write JSON, `fsync` (if durable), `os.replace` -> `.pending` | `PENDING` |
| `INITIALIZED_V2` | `enqueue` for `hint_serves` | `reset_epoch is None` | Write `.writing`, `os.replace` -> `.deferred`, warn stderr | `DEFERRED_NO_EPOCH` |
| `DEFERRED_NO_EPOCH` | Store retention | Exclusive guard and spool eligible for pruning | Delete spool tickets with or without an accompanying database | Ticket removed |
| `PENDING` | `drain(store, conn)` | `BEGIN IMMEDIATE`, `path.is_file()`, `INSERT OR IGNORE INTO spool_receipts` has `rowcount == 1` | Apply event (`intel`, `tool_output`, `activity`, `hint_serves` if epoch matches, `file_edit`, `decisions`), `COMMIT` | `APPLIED_PENDING_UNLINK` |
| `APPLIED_PENDING_UNLINK` | `path.unlink()` + `_sweep_stranded_receipts` | After `COMMIT` | Unlink `.pending`, delete receipt from `spool_receipts` | `DRAINED` |
| `APPLIED_PENDING_UNLINK` | Crash before `unlink`, then next `drain()` | `spool_receipts` already contains `event_id` | `INSERT OR IGNORE` has `rowcount == 0` (no-op apply), commits, unlinks `.pending`, sweeps receipt | `DRAINED` |
| `INITIALIZED_V2` | DB grows > 50 MiB | `_is_over_size_cap() == True` | Refuse new writes; reads continue | `SIZE_CAPPED` |

## State Diagram

```mermaid
stateDiagram-v2
    [*] --> WRITING: "enqueue() [O_CREAT|O_EXCL]"
    WRITING --> PENDING: "os.replace() [normal event]"
    WRITING --> DEFERRED_NO_EPOCH: "os.replace() [hint_serves, epoch=None]"
    DEFERRED_NO_EPOCH --> [*]: "session-store retention prunes spool under exclusive guard"
    WRITING --> ORPHAN_WRITING: "writer crash before replace"
    ORPHAN_WRITING --> [*]: "drain_collect -> _cleanup_interrupted (24h + dead pid)"
    PENDING --> APPLIED_PENDING_UNLINK: "BEGIN IMMEDIATE + receipt + apply + COMMIT"
    APPLIED_PENDING_UNLINK --> DRAINED: "unlink(.pending) + sweep receipt"
    DRAINED --> [*]
```

## Invariants
- **I-SS1 (Exactly-once spool application)**: Every `.pending` ticket is applied at most once even under crash-before-unlink or concurrent drainers, enforced by `BEGIN IMMEDIATE` + `INSERT OR IGNORE INTO spool_receipts (id)` in the same transaction as the domain table update.
- **I-SS2 (Filename/payload ID binding)**: `drain()` verifies `data["id"] == path.stem` before applying.
- **I-SS3 (Rollback before receipt sweep)**: `drain()`'s `finally` checks `if conn.in_transaction: conn.rollback()` before `_sweep_stranded_receipts` so an unhandled exception can never commit a stray receipt and drop an unapplied event.
- **I-SS4 (Invalid session ID isolation)**: Invalid/empty `session_id` never collapses onto a shared `"unknown.db"` (uses unique `fallback-<12hex>` per instance).
- **I-SS5 (Bounded index size)**: `tool_outputs.output_text` is capped at 256 KiB head+tail (`_bound_tool_output_index`) so multi-MB outputs cannot trip the 50 MiB DB cap.
- **I-SS6 (Epoch-checked hint serves)**: Draining `hint_serves` checks `session_meta.reset_epoch == data["reset_epoch"]` inside `BEGIN IMMEDIATE` so stale hints from before `/clear` or compaction are never inserted.
- **I-SS7 (Fail-fast hot path)**: Default `busy_timeout=50ms` (or `0ms` for nonblocking callers) prevents hooks from stalling; queued events remain durable in `.spool/` until the next drain (`drain_for_read` or `drain_collect`).

## Crash Behavior at Each Write Step
1. **Crash during `.writing` creation**: Unlinked in `except BaseException`; on SIGKILL, `.writing` file stays ignored by `drain()` (which only scans `.pending`) and is swept after 24h when PID is dead.
2. **Crash after `os.replace` to `.pending`, before `drain()`**: Ticket stays durable on disk; drained on next write, `drain_for_read` (before checkpoint capture), or `drain_collect` (during background collection).
3. **Crash inside `drain()` before `COMMIT`**: SQLite rolls back; `.pending` file remains and is retried on next drain.
4. **Crash inside `drain()` after `COMMIT`, before `path.unlink()`**: Next `drain()` sees `spool_receipts` already has `id` (`rowcount == 0`), skips re-application, unlinks `.pending`, and sweeps the receipt.
5. **Note on `fsync` for deferred/index-only spool items**: `_enqueue` skips `os.fsync` when `index_only` or `deferred` (non-edit activity in hook) is True for hot-path latency; power loss may drop that non-critical activity record without corrupting SQLite.

## Concurrency Behavior
- **Two sessions**: Separate `<sid>.db` and `<sid>.spool/` directories; zero contention.
- **Two hooks in same session**: SQLite WAL allows concurrent readers during writes. Concurrent `drain()` calls serialize on `BEGIN IMMEDIATE`; the second checks `if not path.is_file()` inside the transaction and sees `spool_receipts` idempotency if the first committed before unlinking.

## Lifecycle Events
- **`/clear` & compaction**: `reset_context_state()` clears context ledgers (`file_reads`, `cached_content`, `command_outputs`, `command_run_streaks`, `hint_serves`, `shadow_fr:*`/`active_fr:*`) in one transaction and bumps `reset_epoch`. Session-level ledgers (`tool_outputs`, `activity_log`, `context_intel_events`, `spool_receipts`, compaction cursor, `session_decisions`) survive.
- **`SessionEnd`**: `drain_collect` drains pending spools for up to 8 inactive sessions within 0.5s; `cleanup_old_stores` removes aged DBs.
- **`uninstall`**: `cleanup` preserves `session-store/` by design; full wipe removes `plugins/data/token-optimizer-*`.

## Recovery
WAL recovery is automatic on next `sqlite3.connect`. Stranded `.pending` files drain automatically via `drain_for_read` or `drain_collect`. Dead `.writing` files older than 24h are cleaned by `_cleanup_interrupted`.

## Defects & Verification
- Verified by [test_state_machine_session_store.py](../../tests/test_state_machine_session_store.py).
