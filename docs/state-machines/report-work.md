# Report Work Coordinator & Input Cache (`report-work`)

## Overview & Storage
- **Owner modules**: `skills/token-optimizer/scripts/_measure/report_work.py`.
- **File path patterns**:
  - Single-flight lock: `<SNAPSHOT_DIR>/report-work.lock` (stable inode, never unlinked).
  - Derived parse/metric cache: `<SNAPSHOT_DIR>/report-inputs.db` (+ `-wal`, `-shm`, mode `0600`, `O_NOFOLLOW`, `WITHOUT ROWID` table `inputs(kind, source, stamp, value)`).
  - `trends.db` coordination tables: `report_sources(path, collected, stamp)` and `report_metrics(path, stamp)`.
  - Retention opt-out sentinel: `<dir>/.DO-NOT-DELETE` (checked by `prune()`).
  - Dashboard publication has a sibling `.meta.json` used to validate cached HTML.
- **Writers**: `report_work.single_flight`, `report_work.Pass.connect`, `report_work.cached`, `report_work.session_versions`, `report_work.remember`, `report_work.prune`.
- **Readers**: `report_work.guarded`, `report_work.cached`, `report_work.indexed`, `report_work.metric_candidates`, `report_work.pending_migrations`.
- **Hooks touching it**: Indirectly via `SessionStart`/`Stop`/`SessionEnd` (`explicit_hook()` detects hook runners and defers heavy report scans without acquiring the lock; `_run_session_end_flush_worker` falls back to checkpoint-only mode if contended).

## States
### Single-Flight Coordinator (`report-work.lock`)
1. `UNLOCKED`: `report-work.lock` exists (or absent) with no active `LOCK_EX` (`fcntl.flock` / `msvcrt.locking`).
2. `ACTIVE_SINGLE_FLIGHT`: One background/CLI report pass holds `LOCK_EX` on `report-work.lock`, sets `_active` `ContextVar`, opens `report-inputs.db`, and yields CPU slices via `checkpoint()` (`CPU_SECONDS=0.4`, `REST_SECONDS=0.6`).
3. `DEFERRED_CONTENDED`: Competing non-blocking `single_flight` attempt gets `EAGAIN`/`EWOULDBLOCK` and immediately returns `_defer(m, name)` and leaves a request for standalone dashboards (`dashboard.report-wait.json`, see [dashboard-daemon](dashboard-daemon.md)). The `compact-instructions --install` command waits up to 2 s.
4. `DEFERRED_HOOK`: `explicit_hook()` is True; `guarded()` never takes the lock or runs a heavy scan (for `generate_standalone_dashboard`, arms self-heal and spawns a detached worker instead).

### Derived Input Cache (`report-inputs.db` row)
1. `INPUTS_CACHE_MISS`: No row matching `(kind, sha256(abs_path), stamp=(version, (mtime_ns, size, ino), extra, prices))`.
2. `INPUTS_CACHE_HIT`: Row exists, zlib-decompresses and JSON-decodes cleanly, source fingerprint is unchanged, and `valid(value)` passes.
3. `INPUTS_CACHE_CORRUPT_SELF_HEAL`: Existing row fails zlib/JSON decode or validation; caller recomputes and replaces via `INSERT OR REPLACE`.
4. `UNSTAMPABLE_EVOLVING`: Source file is still mid-resume (`transcript_stream.needs_resume(path)`) or its `(mtime_ns, size, ino)` changed during `compute()`; result is returned to caller but never persisted.

### Marker Pruner (`prune()`)
- `PRUNE_OPTED_OUT`: Target directory is a symlink or contains `.DO-NOT-DELETE` (0 files removed).
- `PRUNE_ELIGIBLE`: Only regular files (`st_nlink == 1`) older than `days` matching `_MARKER` regex are unlinked.

## Transitions

| From | Event / Trigger | Guard | Action | To |
|---|---|---|---|---|
| `UNLOCKED` | CLI / detached worker calls `guarded(op)` | `not explicit_hook()`, non-blocking `flock(LOCK_EX)` succeeds | Open `report-inputs.db`, set `_active`, run op, release on exit | `ACTIVE_SINGLE_FLIGHT` -> `UNLOCKED` |
| `ACTIVE_SINGLE_FLIGHT` | Second CLI/worker enters `guarded(op)` | `flock(LOCK_EX | LOCK_NB)` fails | Return `_defer(m, name)` and leave one request for standalone dashboards | `DEFERRED_CONTENDED` |
| Any | Hook process enters `guarded(op)` | `explicit_hook() == True` | Return `_defer` (or checkpoint-only for flush worker) | `DEFERRED_HOOK` |
| `INPUTS_CACHE_MISS` | `cached(kind, path, compute)` | `before == fingerprint(path)`, `valid(v)`, not `needs_resume` | Compress + `INSERT OR REPLACE INTO inputs` | `INPUTS_CACHE_HIT` |
| `INPUTS_CACHE_HIT` | Source file changes or version/price key changes | Stamp mismatch | Recompute and replace row | `INPUTS_CACHE_HIT` |
| `INPUTS_CACHE_HIT` | Corrupt zlib/JSON bytes in `inputs.value` | Decode raises `ValueError`/`zlib.error` | Recompute and replace row | `INPUTS_CACHE_CORRUPT_SELF_HEAL` -> `INPUTS_CACHE_HIT` |

## State Diagram

```mermaid
stateDiagram-v2
    [*] --> UNLOCKED
    UNLOCKED --> ACTIVE_SINGLE_FLIGHT: "guarded() [flock LOCK_EX | LOCK_NB]"
    ACTIVE_SINGLE_FLIGHT --> UNLOCKED: "pass completes or process crashes"
    ACTIVE_SINGLE_FLIGHT --> DEFERRED_CONTENDED: "second pass [non-blocking miss]"
    UNLOCKED --> DEFERRED_HOOK: "explicit_hook() == True"

    [*] --> INPUTS_CACHE_MISS
    INPUTS_CACHE_MISS --> INPUTS_CACHE_HIT: "compute valid & fingerprint stable"
    INPUTS_CACHE_MISS --> UNSTAMPABLE_EVOLVING: "file changed mid-compute or needs_resume"
    DEFERRED_HOOK --> [*]: "hook invocation returns without an inline report"
    DEFERRED_CONTENDED --> [*]: "contender returns, a dashboard leaves a request"
    UNSTAMPABLE_EVOLVING --> [*]: "computed result returned without a cache stamp"
    INPUTS_CACHE_HIT --> INPUTS_CACHE_CORRUPT_SELF_HEAL: "zlib/JSON decode error"
    INPUTS_CACHE_CORRUPT_SELF_HEAL --> INPUTS_CACHE_HIT: "recompute + INSERT OR REPLACE"
```

## Invariants
- **I-RW1 (Single-flight mutual exclusion)**: At most one report pass holds `report-work.lock` at any time; competing passes defer immediately rather than stacking behind it.
- **I-RW2 (Stable lock inode)**: `report-work.lock` is never unlinked, avoiding inode-divergence races across `flock` holders.
- **I-RW3 (No evolving/incomplete cache poisoning)**: `cached()` never persists a result if `transcript_stream.needs_resume(path)` is True or `fingerprint(path)` changed during `compute()`.
- **I-RW4 (Symlink & retention safety)**: `Pass.connect()` refuses symlinked `report-inputs.db` (`O_NOFOLLOW`, `0600`); `prune()` refuses symlinks, hardlinks (`st_nlink != 1`), unrelated filenames, and any directory containing `.DO-NOT-DELETE`.
- **I-RW5 (Transaction coupling for `report_sources`)**: `remember(conn, ...)` executes in the same `trends.db` transaction as `session_log`, so a rollback puts the transcript back in the work queue even if `report-inputs.db` kept the parsed entry.

## Crash Behavior at Each Write Step
1. **Crash while holding `report-work.lock`**: OS kernel closes the file descriptor and releases `flock`/`msvcrt` lock immediately; next pass acquires cleanly with zero stale-lock window.
2. **Crash mid-write to `report-inputs.db`**: SQLite WAL rolls back uncommitted transaction; prior cached parses remain reusable for the next pass.
3. **Crash leaving corrupt `inputs.value` blob**: Next read catches `zlib.error`/`ValueError` and self-heals by recomputing and replacing the row.

## Concurrency Behavior
- **Two sessions**: Hooks never acquire `report-work.lock` (`explicit_hook()` short-circuits to `_defer`).
- **Two CLI/daemon passes**: Non-blocking `flock` ensures strictly one active scanner; the loser returns `_defer` (`refresh_pending: True` or cached dashboard path).
- **Nested calls in same process**: `_active` `ContextVar` makes `guarded()` re-entrant so inner helpers share the single lock and `report-inputs.db` connection.

## Lifecycle Events
- **`/clear` & Compaction**: Untouched (global historical report state, not per-turn context).
- **`SessionEnd`**: Flush worker acquires `report-work.lock` if free; if contended, degrades to `hook_only()` checkpoint-only mode.
- **`uninstall`**: `report-inputs.db` and `report-work.lock` live in `<SNAPSHOT_DIR>` and are preserved by `cleanup` until full data purge.

## Recovery
Deleting `report-inputs.db` (and `-wal`/`-shm`) is always safe: it is a purely derived cache and rebuilds incrementally on the next report pass.

## Defects & Verification
- No confirmed invariant violations on current code.
- Verified by [test_state_machine_report_work.py](../../tests/test_state_machine_report_work.py).

Automatic compaction reuses transcript boundaries and per-session replay results. The replay key includes the formula version, effective pricing, and a digest of the deduplicated turns, receipt-selected boundaries, and replay stops. Cross-session deduplication and changed receipts therefore invalidate replay independently of transcript changes.
