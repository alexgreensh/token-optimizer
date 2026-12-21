# Context-Reset Coordination & Reset Epoch (`context-reset`)

## Overview & Storage
- **Owner modules**: `skills/token-optimizer/scripts/reset_epoch.py` (`ResetEpochMixin`, `bump_reset_epoch`, `snapshot_reset_epoch`), `skills/token-optimizer/scripts/_measure/context_reset_marker.py` (`publish`, `latest`), `skills/token-optimizer/scripts/compact_markers.py` (`compact_boundary_id`, `should_invalidate_for_id`), `skills/token-optimizer/scripts/session_store.py` (`reset_context_state`, `clear_file_entries`, `mark_context_reset`, `context_reset_at`), `skills/token-optimizer/scripts/read_cache.py` (`_scan_for_compaction`, `handle_clear_compacted`).
- **File path patterns**:
  - Monotonic generation counter: `session_store/<sid>.db` -> `session_meta(key='reset_epoch')`.
  - Deferred reset markers (when SQLite is busy during reset): `session-store/<sid>.resets/<32hex>.pending` (hook) or `.retry` (strict explicit clear).
  - Plain timestamp reset marker (for `refetch_guard`): `<SNAPSHOT_DIR>/tool-archive/.context-reset-<sid>`.
  - Overflow pending reset tickets (when striped flock is busy): `<marker>.pending/<repr(ts)>.reset`.
  - Striped OS lock: `<SNAPSHOT_DIR>/session-store/.context-reset-guard-<0..f>`.
  - Compaction scan cursor: `session_meta(key='_compact_scan_cursor')` (`{v: 2, paths: {path: offset}, seen: [ids], cm: {path: [c, u, t]}}`).
- **Writers**: `SessionStore.reset_context_state`, `clear_file_entries`, `defer_context_reset`, `context_reset_marker.publish`, `read_cache._scan_for_compaction`.
- **Readers**: `ResetEpochMixin.upsert_file_entry`, `apply_deferred_resets`, `context_reset_marker.latest`, `refetch_guard.context_reset_at`.
- **Hooks touching it**: `PreToolUse:Read` (proactive compaction scan + epoch snapshot), `PreCompact` (`read_cache --clear`), `SessionStart` (`source=compact|clear` -> `read_cache --clear-compacted`), `CwdChanged` (`read_cache --clear`), `PostToolUse:mcp__.*` (`refetch_guard.repeat_pointer`).

## States
### Reset Epoch (`session_meta.reset_epoch`)
1. `EPOCH_0`: No reset has occurred (`reset_epoch` row absent; reads as `0`).
2. `EPOCH_N`: `N >= 1` context resets have committed; every pre-reset writer holding `< N` is rejected.
3. `DEFERRED_RESET_PENDING`: A reset could not acquire SQLite immediately and dropped a `.pending`/`.retry` marker in `<sid>.resets/`; next connection or guarded write applies `reset_context_state()` before proceeding.
4. `EPOCH_CORRUPT`: External corruption wrote a non-integer value into `session_meta.reset_epoch`. Guarded writes DROP (return `False`, fail-open); next `bump_reset_epoch` heals to a strictly higher monotonic floor `>= max(time.time_ns(), 1_000_000_000)` (**Fixed in D10**).

### Archive Reset Marker (`.context-reset-<sid>`)
1. `NO_RESET`: Marker and `.pending/` absent; `latest()` returns `0.0`.
2. `PUBLISHED_T`: Primary marker holds monotonic `repr(T)` (`T > 0`); `latest()` returns `T`.
3. `TICKET_QUEUED`: Striped flock busy (`wait=False`); `<repr(T)>.reset` ticket touched in `<marker>.pending/`; `latest()` returns `max(primary, pending_tickets)`.
4. `FAIL_OPEN_INF`: Marker unreadable/corrupt, non-finite float, or `>= 64` pending tickets; `latest()` returns `math.inf` (treats all prior archives as pre-reset, fail-open).

## Transitions

| From | Event / Trigger | Guard | Action | To |
|---|---|---|---|---|
| `EPOCH_N` | `/clear`, `PreCompact`, `CwdChanged`, `SessionStart(compact\|clear)`, or proactive `_scan_for_compaction` | SQLite writable | Delete context ledgers in one transaction + `bump_reset_epoch` (`N -> N+1`) + `publish(.context-reset-<sid>, now)` | `EPOCH_{N+1}` |
| `EPOCH_N` | Reset when SQLite locked | `OperationalError` locked/busy | `defer_context_reset(strict=...)` creates `<rand>.pending` or `.retry` | `DEFERRED_RESET_PENDING` |
| `DEFERRED_RESET_PENDING` | Next `SessionStore._connect()` or guarded `upsert_file_entry()` | Marker present matching caller mode | Calls `reset_context_state()`, unlinks drained markers | `EPOCH_{N+1}` |
| `EPOCH_N` | `upsert_file_entry(..., expected_reset_epoch=E)` | `E == N` inside `BEGIN IMMEDIATE` and no post-commit deferred reset | Insert/update `file_reads` (and optional `cached_content`), commit, return `True` | `EPOCH_N` |
| `EPOCH_N` | Stale writer `upsert_file_entry(..., expected_reset_epoch=E)` | `E != N` or `EPOCH_CORRUPT` or unparseable `E` | `rollback()`, drop write, return `False` | `EPOCH_N` |
| `NO_RESET` / `PUBLISHED_T` | `context_reset_marker.publish(marker, now)` | Striped flock acquired | Merge `max(now, previous, pending_tickets)`, write temp + `fsync` (if `wait`), `os.replace`, unlink merged tickets | `PUBLISHED_{max}` |
| `PUBLISHED_T` | `context_reset_marker.publish(marker, now, wait=False)` | Striped flock busy | Touch `<marker>.pending/<repr(now)>.reset` | `TICKET_QUEUED` |

## State Diagram

```mermaid
stateDiagram-v2
    [*] --> EPOCH_0
    EPOCH_0 --> EPOCH_N: "reset_context_state() [N=1]"
    EPOCH_N --> EPOCH_N: "guarded upsert [expected==N] -> accept; [expected!=N] -> drop"
    EPOCH_N --> DEFERRED_RESET_PENDING: "reset locked -> defer_context_reset()"
    DEFERRED_RESET_PENDING --> EPOCH_N: "apply_deferred_resets() [N -> N+1]"
    EPOCH_N --> EPOCH_CORRUPT: "external non-integer write"
    EPOCH_CORRUPT --> EPOCH_N: "next reset_context_state() heals to monotonic ns floor (D10 fixed)"
```

## Invariants
- **I-CR1 (No post-reset resurrection)**: A writer that snapshotted epoch `E` before a reset (`E -> E+1`) can never commit a `file_reads` row after the reset.
- **I-CR2 (Strictly monotonic generation)**: `reset_epoch` never moves backwards across any transition; external corruption heals to a strictly higher monotonic nanosecond floor instead of rolling back to `1`. (**Fixed in D10.**)
- **I-CR3 (Monotonic archive reset timestamp)**: `context_reset_marker.publish` always writes `max(now, previous, pending)` so `.context-reset-<sid>` never moves backwards.
- **I-CR4 (Fail-open on unreadable archive reset marker)**: Corrupt marker or `>= 64` pending tickets returns `math.inf` so `refetch_guard` never falsely suppresses a legitimate re-fetch.
- **I-CR5 (Structured compaction marker parsing)**: `compact_boundary_id` parses JSON lines and inspects structured fields (`compact_boundary`, `microcompact_boundary`, `isCompactSummary`, `context_management`), so reading source files that quote marker strings never triggers false resets.
- **I-CR6 (Context-management watermark monotonicity)**: `cm:<client_cut>:<uses>:<tokens>` invalidates only when a cumulative total strictly exceeds the watermark; full boundaries (`u:*`/`h:*`) reset the watermark to `[0, 0, 0]`.

## Crash Behavior at Each Write Step
1. **Crash inside `reset_context_state()`**: Single SQLite transaction rolls back completely; no half-cleared tables.
2. **Crash after `defer_context_reset()` touch**: `.pending`/`.retry` marker persists on disk and is applied by the next connection or guarded write.
3. **Crash in `context_reset_marker.publish` before `os.replace`**: Temp `.context-reset-<pid>-<hex>.tmp` unlinked in `finally` (or swept after 24h when PID is dead by `_clean`).
4. **Crash in `context_reset_marker.publish` after `os.replace`, before unlinking `.pending/*.reset`**: Primary marker is already `>=` all merged tickets; next publisher merges harmlessly and unlinks them.

## Concurrency Behavior
- **Writer vs. Resetter**: `upsert_file_entry` checks epoch inside `BEGIN IMMEDIATE`, commits, then re-checks `apply_deferred_resets(guarded_write=True)` and `get_reset_epoch() == expected` after releasing the write lock to catch a reset that deferred while the writer held the lock.
- **Two concurrent `publish` calls**: Serialized by 16-stripe OS flock `.context-reset-guard-<0..f>`; nonblocking contender drops a `.reset` ticket in `.pending/` that `latest()` immediately includes.

## Lifecycle Events
- **`/clear`**: Fires `SessionStart(source=clear)` -> `read_cache --clear-compacted` (5s busy timeout, loud on failure) -> bumps `reset_epoch` + publishes `.context-reset-<sid>` + clears resume dedup markers.
- **Compaction**: Fires `PreCompact` (`read_cache --clear`) + `SessionStart(source=compact)` (`--clear-compacted`) + proactive `_scan_for_compaction` on next Read.
- **`SessionEnd`**: Preserved with session store until age cleanup.
- **`uninstall`**: Preserved by `cleanup`; purged on full data wipe.

## Recovery
Deferred `.resets/` markers and `.pending/*.reset` tickets self-drain automatically. Corrupt `reset_epoch` fails open (drops guarded writes) until the next reset heals it to `'1'`.

## Defects & Verification
- **D10 (FIXED)**: `bump_reset_epoch` now validates integer strings and heals corrupted `reset_epoch` values to a strictly higher monotonic floor `max(time.time_ns(), _LAST_HEAL_EPOCH + 1, 1_000_000_000)`. Verified by passing regression test `test_defect_d10_corrupt_epoch_heal_aba_rollback` in [test_state_machine_context_reset.py](../../tests/test_state_machine_context_reset.py).
