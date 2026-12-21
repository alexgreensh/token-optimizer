# Next Actions & Apply-Safe State (`next-actions`)

## Overview & Storage
- **Owner modules**: `skills/token-optimizer/scripts/_measure/next_actions.py`, `skills/token-optimizer/scripts/_measure/apply_safe.py`.
- **File path patterns**:
  - Cached 30-day recommendation report: `<SNAPSHOT_DIR>/next_report.json` (mode `0600`).
  - Cached apply-safe plan: `<SNAPSHOT_DIR>/next_apply_plan.json` (1-hour TTL).
  - User declined-action set: `<SNAPSHOT_DIR>/next_declined.json` (`{action_id: ISO_date}`).
  - Status-bar action badge & cooldown history: `<SNAPSHOT_DIR>/next_action.json`, `<SNAPSHOT_DIR>/next_action_history.json`.
  - Background refresh lock & Windows handoff marker: `<SNAPSHOT_DIR>/next_refresh.lock`, `<SNAPSHOT_DIR>/next_refresh_pid.json`.
  - Apply-safe execution audit log: `<SNAPSHOT_DIR>/apply_safe_receipts.jsonl`.
- **Writers**: `next_actions._refresh`, `next_actions.main` (`decline`/`restore`), `next_actions.on_savings_refresh`, `next_actions._start_refresh`, `apply_safe`.
- **Readers**: `next_actions._foreground_report`, `next_actions.status_action`, `next_actions._result`, `status_bar_refresh`.
- **Hooks touching it**: `SessionEnd` / savings refresh (`on_savings_refresh`), `statusline` / status-bar refresh (`status_action`), CLI `/token-optimizer:next` and `/token-optimizer:apply-safe`.

## States
### Next Report Cache (`next_report.json`)
1. `PREPARING`: `next_report.json` absent, corrupt, or missing `schema==1` / `candidates` / `items`; foreground falls back to cached summaries and triggers background `_start_refresh()`.
2. `REPORT_CACHED`: Valid `schema==1` report on disk with `candidates` and `items`.

### Refresh Worker Lock (`next_refresh.lock`)
1. `IDLE`: `next_refresh.lock` unheld.
2. `REFRESH_LOCKED`: Exclusive `flock` held (on POSIX, acquired by parent via `_acquire(lock, timeout=0)` and inherited by detached child via `pass_fds=(fd,)`; on Windows, tracked via `next_refresh_pid.json` for up to `WINDOWS_HANDOFF_SECONDS=30`).

### Per-Action Decline State (`next_declined.json`)
1. `ACTION_VISIBLE`: Action ID not present in `next_declined.json`.
2. `ACTION_DECLINED`: Action ID recorded with ISO date; `_result()` moves it to `hidden` (`why="declined"`).
3. `ACTION_RESTORED`: Action ID removed by `measure.py next restore <id>` (returns to `ACTION_VISIBLE`).

### Status Badge Cooldown (`next_action.json` + `next_action_history.json`)
1. `STATUS_BADGE_NONE`: No firm action `>= $5/mo` or badge expired.
2. `STATUS_BADGE_ACTIVE`: Firm action `>= $5/mo` seen within last 7 days (`age < 7`); `next_action.json` holds `{id, short, net_usd_month, first_seen, computed_at}`.
3. `STATUS_BADGE_EXPIRED_7D`: Same action held for `7 <= age < 37` days without doubling; `next_action.json` cleared to `{}`.
4. `STATUS_BADGE_REARMED_2X_OR_37D`: Monthly savings doubled (`amount >= 2 * old_amount`) or `age >= 37` days; `first_seen` resets to `now` and badge re-activates.

## Transitions

| From | Event / Trigger | Guard | Action | To |
|---|---|---|---|---|
| `PREPARING` | `measure.py next` | `next_refresh.lock` free | Spawn detached `--refresh-cache` worker with inherited lock FD | `REFRESH_LOCKED` |
| `REFRESH_LOCKED` | Worker finishes `_refresh()` | `summary`, `plan`, `pool` valid | Atomic `_write(next_report.json)`, exit releases lock | `REPORT_CACHED` + `IDLE` |
| `ACTION_VISIBLE` | `measure.py next decline <id>` | `id in IDS` | Read-modify-write `next_declined.json` (**unlocked — see D17**) | `ACTION_DECLINED` |
| `ACTION_DECLINED` | `measure.py next restore <id>` | `id in IDS` | Remove `id` from `next_declined.json` (**unlocked — see D17**) | `ACTION_VISIBLE` |
| `STATUS_BADGE_NONE` | `on_savings_refresh(summary)` | Firm action `>= $5/mo`, `period_days == 30` | Write `next_action_history.json` + `next_action.json` | `STATUS_BADGE_ACTIVE` |
| `STATUS_BADGE_ACTIVE` | `on_savings_refresh` (`7 <= age < 37`) | `amount < 2 * old_amount` | Keep `history`, write `{}` to `next_action.json` | `STATUS_BADGE_EXPIRED_7D` |
| `STATUS_BADGE_EXPIRED_7D` | `on_savings_refresh` | `amount >= 2 * old_amount` or `age >= 37` | Reset `first_seen = now`, republish `next_action.json` | `STATUS_BADGE_ACTIVE` |

## State Diagram

```mermaid
stateDiagram-v2
    [*] --> PREPARING
    PREPARING --> REFRESH_LOCKED: "next [_start_refresh acquires lock]"
    REFRESH_LOCKED --> REPORT_CACHED: "_refresh() atomic write"
    REPORT_CACHED --> REFRESH_LOCKED: "next [background refresh]"

    [*] --> ACTION_VISIBLE
    ACTION_VISIBLE --> ACTION_DECLINED: "decline <id>"
    ACTION_DECLINED --> ACTION_VISIBLE: "restore <id>"

    [*] --> STATUS_BADGE_NONE
    STATUS_BADGE_NONE --> STATUS_BADGE_ACTIVE: "firm action >= $5/mo"
    STATUS_BADGE_ACTIVE --> STATUS_BADGE_EXPIRED_7D: "age >= 7d & amount < 2x"
    STATUS_BADGE_EXPIRED_7D --> STATUS_BADGE_ACTIVE: "amount >= 2x or age >= 37d"
```

## Invariants
- **I-NA1 (Single-flight background refresh)**: At most one `--refresh-cache` worker holds `next_refresh.lock` at a time; POSIX FD inheritance closes the spawn-to-acquire gap.
- **I-NA2 (Validated action IDs)**: Only IDs in `IDS = ('apply_safe', 'cold_fresh', 'skill_list', 'writes', 'stale_reads', 'routing')` can be declined or restored; unknown IDs exit 2 without touching disk.
- **I-NA3 (No lost decline/restore updates)**: Concurrent `decline`/`restore` updates to `next_declined.json` and `on_savings_refresh` updates to `next_action_history.json` serialize under `_exclusive()` sidecar locks so updates are never lost. (**Fixed in D17.**)
- **I-NA4 (Atomic 0600 JSON replacement)**: `_write()` stages into a `0600` temp file in the target directory, replaces via `os.replace`, and unlinks the temp file in `finally` on failure.
- **I-NA5 (Fail-open corrupt JSON reads)**: Corrupt or non-dict `next_report.json`, `next_declined.json`, `next_apply_plan.json`, or `next_action.json` returns `{}` and degrades to `PREPARING` / `None`.

## Crash Behavior at Each Write Step
1. **Crash during `_write()` before `os.replace`**: Prior JSON file stays intact; `finally` cleans temp file (or if `SIGKILL`, leaves a harmless `.next_*.json*` temp file). `_write()` flushes and `os.fsync`s the temp file before `os.replace` and `os.fsync`s the parent directory after rename (**Fixed in D14**).
2. **Crash during POSIX `_start_refresh` after `spawn_detached`**: Child holds the inherited `flock` FD; if child crashes, kernel releases lock immediately.
3. **Crash during Windows handoff**: `next_refresh_pid.json` verifies `(pid, process_start(pid))` and expires after `WINDOWS_HANDOFF_SECONDS=30`.

## Concurrency Behavior
- **Two sessions**: Background refresh is single-flight via `next_refresh.lock`.
- **Two concurrent `decline`/`restore` invocations**: Serialized under `_exclusive(directory / '.next_declined.lock')`; `on_savings_refresh` similarly serializes `next_action_history.json` under `_exclusive(directory / '.next_action_history.lock')` (**Fixed in D17**).

## Lifecycle Events
- **`/clear` & Compaction**: Untouched (user-level 30-day recommendations).
- **`SessionEnd`**: Savings refresh invokes `on_savings_refresh` to keep `next_action.json` and `next_apply_plan.json` fresh.
- **`uninstall`**: Files in `<SNAPSHOT_DIR>` are preserved by `cleanup` until full data purge.

## Recovery
Deleting `next_report.json`, `next_apply_plan.json`, or `next_action.json` is safe and rebuilds on the next `measure.py next` or savings refresh. Deleting `next_declined.json` restores all hidden actions.

## Defects & Verification
- **D17 (FIXED)**: `decline`/`restore` and `on_savings_refresh` now guard `next_declined.json` and `next_action_history.json` with `_exclusive()`. Verified by passing regression test `test_defect_d17_concurrent_declines_lose_update` in [test_state_machine_next_actions.py](../../tests/test_state_machine_next_actions.py).
- **D14 (FIXED)**: `next_actions._write()` now `os.fsync`s the temp file and parent directory around `os.replace`.
