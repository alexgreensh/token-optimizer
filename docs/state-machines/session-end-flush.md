# Session-End Flush, Backfill & Dashboard Self-Heal (`session-end-flush`)

## Overview & Storage
- **Owner modules**: `skills/token-optimizer/scripts/session_end.py`, `skills/token-optimizer/scripts/_measure/lifecycle.py` (`_dispatch_session_end_flush`, `_run_session_end_flush_worker`, `_session_refresh_due`, `_dashboard_hook_backoff_active`), `skills/token-optimizer/scripts/_measure/session_flush_lock.py` (`acquire`, `release`), `skills/token-optimizer/scripts/_measure/dashboard_heal_claim.py` (`claim`), `skills/token-optimizer/scripts/_measure/selfheal_guard.py` (`backoff_active`, `clear_backoff`, `_write_backoff`, `check`), `skills/token-optimizer/scripts/_measure/status_bar_lock.py` (`acquire`, `adopt`, `release`).
- **File path patterns**:
  - Flush singleton lock: `<SNAPSHOT_DIR>/.session-end-flush.guard` (OS flock) + `<SNAPSHOT_DIR>/.session-end-flush.lock/owner` (`"<pid> <32hex>"`).
  - Refresh throttle: `<SNAPSHOT_DIR>/.last-session-end-refresh` (2 min window, touched at attempt time).
  - Deep backfill state: `<SNAPSHOT_DIR>/.initial-backfill-attempts` (integer 0..5), `<SNAPSHOT_DIR>/.initial-backfill-done`.
  - Dashboard hook backoff: `<SNAPSHOT_DIR>/dashboard.hook.backoff` (version-stamped, active up to 1h while on-disk dashboard is newer).
  - Dashboard self-heal claim & backoff: `<SNAPSHOT_DIR>/dashboard.heal.claim.guard` (OS flock), `<SNAPSHOT_DIR>/dashboard.heal.lock` (PID), `<SNAPSHOT_DIR>/dashboard.heal.backoff` (reason, round, start times and wait; 15 min after a 1500s stop that stored new results, else 24h), `<SNAPSHOT_DIR>/dashboard.selfheal.build.lock` (build flock).
  - Status-bar refresh lock: `<SNAPSHOT_DIR>/status-bar-lock` + striped `.status-refresh-guard-<0..f>` + temp `.status-refresh-owner-<pid>-<32hex>.tmp`.
- **Writers**: `session_flush_lock`, `_run_session_end_flush_worker`, `dashboard_heal_claim`, `selfheal_guard`, `status_bar_lock`.
- **Readers**: `_run_session_end_flush_worker`, `_session_refresh_due`, `_dashboard_hook_backoff_active`, `selfheal_guard.backoff_active`, `status_bar_lock`.
- **Hooks touching it**: `Stop`, `SessionEnd` (`session_end.py` fast path in `module_runner.py`, fallback in `stop_runner.py`), detached flush/self-heal/status-bar workers.

## States
### 1. Flush Singleton Lock (`session_flush_lock.py`)
1. `IDLE`: `.session-end-flush.lock/` absent.
2. `LOCKED`: `.session-end-flush.guard` flocked + `.session-end-flush.lock/owner` holds `"<live_pid> <32hex>"`.
3. `STALE_DEAD_OWNER`: `.session-end-flush.lock/owner` holds valid `"<dead_pid> <32hex>"`; next `acquire()` unlinks `owner`, `rmdir`s lock dir, and re-creates cleanly.
4. `STALE_NO_OWNER`: `.session-end-flush.lock/` exists without `owner` (crash between `mkdir` and `write_text`); reclaimable once `age > max_age_seconds` (120s).
5. `STALE_CORRUPT_OWNER`: `.session-end-flush.lock/owner` exists with empty/truncated/malformed content; reclaimable once `max(marker_mtime, owner_mtime)` ages past `max_age_seconds` (120s). (Fixed in **D1**; `owner` is also now published atomically via `.owner.<pid>.<nonce>.tmp` + `os.replace`.)

### 2. Initial Deep Backfill
`UNBACKFILLED` -> `ATTEMPTING_1..4` -> `BACKFILL_DONE` (either completed cleanly OR reached `attempts >= 5`, retiring unconditionally even under `_HookTimeout`).

### 3. Dashboard Self-Heal (`dashboard_heal_claim` + `selfheal_guard`)
`IDLE` -> `CLAIMED` (`dashboard.heal.lock` created `O_EXCL` with PID) -> `INFLIGHT` (child holds `dashboard.selfheal.build.lock`) -> (`COMPLETED` | `BACKED_OFF_15M` | `BACKED_OFF_24H` via `dashboard.heal.backoff`). A round is new progress only through a result in `report-inputs.db` about a file last changed before the first round; at most 4 rounds in any 24 h.

### 4. Status-Bar Refresh Lock (`status_bar_lock.py`)
`FREE` -> `CLAIMED_BY_PARENT` (`<token> <parent_pid>` published with `fsync` + `os.replace`) -> `ADOPTED_BY_CHILD` (`adopt()` re-publishes `<token> <child_pid>`) -> `FREE` (`release()` checks token match and unlinks).

## Transitions

| From | Event / Trigger | Guard | Action | To |
|---|---|---|---|---|
| `IDLE` | Flush worker `acquire()` | OS flock acquired + `mkdir` succeeds | Write `owner` (`<pid> <hex>`) | `LOCKED` |
| `LOCKED` | Worker finishes (`release()`) | `owner` text matches self | Unlink `owner`, `rmdir`, unlock & close guard fd | `IDLE` |
| `STALE_DEAD_OWNER` | Next worker `acquire()` | `owner` valid format and `owner_is_gone(pid)` | Unlink `owner`, `rmdir`, `mkdir`, write new `owner` | `LOCKED` |
| `STALE_NO_OWNER` | Next worker `acquire()` | `age > max_age_seconds` (120s) | `rmdir`, `mkdir`, write new `owner` | `LOCKED` |
| `STALE_CORRUPT_OWNER` | Next worker `acquire()` | Newer of marker and owner mtimes is older than 120s by default | Remove malformed owner and leftover owner temp files, then republish | `LOCKED` |
| `UNBACKFILLED` | Flush runs (`not .initial-backfill-done`) | Always | Increment `.initial-backfill-attempts` BEFORE `collect_sessions`; if `>= 5` or `collect_sessions` finishes, touch `.initial-backfill-done` | `ATTEMPTING` or `BACKFILL_DONE` |
| `IDLE` (self-heal) | Hook dashboard regen hits `_HookTimeout` | `not backoff_active` and `not inflight` | `dashboard_heal_claim.claim()` creates `dashboard.heal.lock` (`O_EXCL`), spawns detached child | `CLAIMED` |
| `IDLE` (self-heal) | Session-end worker built the page, sessions of the last 30 days still unread | First time, or fewer left than at the last handover and 15 min later, or 24h later | `selfheal_guard.hand_over()` notes count and time in `dashboard.heal.handover`, then the same claim and child, after the report lock is free | `CLAIMED` |
| `INFLIGHT` (self-heal) | Child exceeds 1500s | New results stored, fewer than 4 rounds in 24h | `_write_backoff` with `wait 900`, `os._exit(3)` | `BACKED_OFF_15M` |
| `INFLIGHT` (self-heal) | Child exceeds 1500s or 1536 MB RSS | Memory, no new results, or 4th round | `_write_backoff` with the full wait, `os._exit(3)` | `BACKED_OFF_24H` |
| `INFLIGHT` (self-heal) | Build returns | Page file changed (`finished()`) | Unlink `dashboard.heal.backoff`; an unchanged page keeps the rounds | `IDLE` |
| `BACKED_OFF_15M` | 15 min elapsed or `clear_backoff()` | `age >= 900` or file unlinked | `backoff_active()` returns `False`, next hook starts the next round | `IDLE` |
| `BACKED_OFF_24H` (also a damaged or older marker) | 24h elapsed or `clear_backoff()` | `age >= 86400` or file unlinked | `backoff_active()` returns `False` | `IDLE` |

## State Diagram

```mermaid
stateDiagram-v2
    [*] --> IDLE
    IDLE --> LOCKED: "session_flush_lock.acquire()"
    LOCKED --> IDLE: "release() [owner matches]"
    LOCKED --> STALE_DEAD_OWNER: "worker killed after writing owner"
    LOCKED --> STALE_NO_OWNER: "worker killed between mkdir and write_text"
    [*] --> STALE_CORRUPT_OWNER: "worker encounters malformed owner left on disk"
    STALE_CORRUPT_OWNER --> LOCKED: "acquire() [newest marker or owner mtime older than 120s]"
    STALE_DEAD_OWNER --> LOCKED: "acquire() [owner_is_gone -> reclaim]"
    STALE_NO_OWNER --> LOCKED: "acquire() [age > 120s -> reclaim]"
```

## Invariants
- **I-SEF1 (Crash-recoverable flush lock)**: A worker killed at ANY step of `session_flush_lock.acquire()` is reclaimable once the owner dies or `max_age_seconds` elapses; no crash can permanently wedge future flushes. (**Fixed in D1.**)
- **I-SEF2 (Bounded deep backfill)**: `.initial-backfill-attempts` increments BEFORE `collect_sessions` so even `_HookTimeout` (a `BaseException`) advances toward the 5-attempt retirement cap.
- **I-SEF3 (Attempt-time throttle)**: `.last-session-end-refresh` is consumed at attempt time so a timed-out flush still suppresses re-runs for 2 minutes.
- **I-SEF4 (Fail-closed self-heal claim on storage errors)**: `dashboard_heal_claim.claim()` returns `False` when the data dir is unwritable/degraded so hooks cannot enter a detached spawn storm. (**Fixed in D7.**)
- **I-SEF5 (Atomic self-heal backoff write)**: `selfheal_guard._write_backoff` publishes atomically via `mkstemp` + `fsync` + `os.replace` so readers never observe partial state. (**Fixed in D7.**)
- **I-SEF6 (Token-verified status-bar handoff)**: `status_bar_lock.adopt()` and `release()` check the 32-hex token under striped flock so a slow child cannot release a newer holder's lock.

## Crash Behavior at Each Write Step
1. **Crash in `session_flush_lock.acquire` after `mkdir`, before `owner` write completes**:
   - If `owner` was not created at all: recovers after 120s (`STALE_NO_OWNER`).
   - If an old writer left an empty or partial `owner`, D1 recovery reclaims it after 120s measured from the newer marker or owner mtime. The current writer replaces `owner` atomically.
2. **Crash in `dashboard_heal_claim.claim` on unwritable `SNAPSHOT_DIR`**: `except OSError: return True` grants the claim on every hook call, causing a spawn storm (**Defect D7**).
3. **Crash in `status_bar_lock._publish`**: Uses `O_EXCL` temp + `fsync` + `os.replace`; orphan temps older than 24h from dead PIDs are swept by `_sweep`.

## Concurrency Behavior
- **Two concurrent Stop/SessionEnd workers**: `.session-end-flush.guard` OS flock serializes `acquire()`; contender returns `None` immediately and logs `"skipped: another refresh was already running"`.
- **Two concurrent `status_bar_lock.acquire` calls**: Serialized by 16-stripe OS flock; live owner PID is never stolen even past stale age.
- **Concurrent self-heal claims**: Serialized by `dashboard.heal.claim.guard` OS flock + `O_EXCL` on `dashboard.heal.lock` (except on `OSError`, which fails open via **D7**).

## Lifecycle Events
- **`/clear`**: Triggers `SessionEnd` -> `session_end.handled()` marks keepwarm ended and spawns detached flush worker.
- **Compaction**: Does not trigger flush directly.
- **`SessionEnd`**: Fast path in `session_end.handled()` spawns detached `session-end-flush-worker` (under 1.5s host ceiling); cloud VMs run inline within remaining hook budget.
- **`uninstall`**: `cleanup` stops dashboard daemon and removes OS schedulers; data markers remain unless full wipe.

## Recovery
The next eligible worker reclaims an aged corrupt `owner` while holding the guard flock. To force an immediate self-heal retry, remove `dashboard.heal.backoff` and `dashboard.hook.backoff`.

## Defects & Verification
- **D1 (FIXED)**: `session_flush_lock.acquire` now falls back to `max(marker_mtime, owner_mtime)` against `max_age_seconds` on corrupt/empty `owner` files and publishes `owner` atomically. Verified by passing regression test `test_defect_d1_truncated_owner_permanently_deadlocks_flush_lock` in [test_state_machine_session_end_flush.py](../../tests/test_state_machine_session_end_flush.py).
- **D7 (FIXED)**: `dashboard_heal_claim.claim` now fails closed (`return False`) on `OSError` / guard acquisition failure, and `selfheal_guard._write_backoff` publishes atomically with `fsync` + `os.replace`. Verified by passing regression test `test_defect_d7_dashboard_heal_claim_fails_open_on_unwritable_dir` in [test_state_machine_session_end_flush.py](../../tests/test_state_machine_session_end_flush.py).
