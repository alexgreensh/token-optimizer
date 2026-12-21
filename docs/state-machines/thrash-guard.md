# Runtime Thrash Guard (`thrash-guard`)

## Overview & Storage
- **Owner modules**: `skills/token-optimizer/scripts/thrash_guard.py`, `skills/token-optimizer/scripts/session_store.py` (`get_command_streak`, `upsert_command_streak`), `skills/token-optimizer/scripts/cursor_thrash.py`.
- **File path patterns**:
  - Streak table: `<SNAPSHOT_DIR>/session-store/<store_id>.db` -> `command_run_streaks(command_hash PRIMARY KEY, command_text, output_hash, streak, nudged_streak, last_ts, fail_streak, fail_nudged_streak, inline_run_count, inline_nudged_count)`.
  - Edit-detection table: bare `<SNAPSHOT_DIR>/session-store/<session_id>.db` -> `activity_log(tool_bucket='edit', timestamp)`.
- **Writers**: `thrash_guard.check` -> `SessionStore.upsert_command_streak`.
- **Readers**: `thrash_guard.check` (`get_command_streak`, `_workspace_changed_since`).
- **Hooks touching it**: `PostToolUse:Bash`, `PostToolUseFailure:Bash` (via `bash_compress_hook.py`), Cursor `postToolUse:Shell` (`cursor_thrash.py`).

## States
Per `(store_id, normalized_command_hash)`:
1. `UNSEEN`: No row in `command_run_streaks`.
2. `ACCUMULATING`: Row exists with `streak < threshold` (3 normal, 6 for truncating filter `tail|head|wc|grep -c/-m`), `fail_streak < 3`, `inline_run_count < 8`, and `now - last_ts <= 1800s`.
3. `NUDGED_IDENTICAL`: `streak >= threshold` and (`nudged_streak is None` or `streak >= nudged_streak + 3`); emits identical-output nudge and records `nudged_streak = streak`.
4. `NUDGED_BURN`: Consecutive failures with DIFFERENT outputs reached `fail_streak >= 3` (cooldown `+3`) and identical nudge did not fire; emits burn nudge.
5. `NUDGED_INLINE`: Normalized heredoc body `>= 300` chars reached `inline_run_count >= 8` (cooldown `+8`) and neither higher-priority nudge fired; emits inline-script nudge.
6. `COOLDOWN`: Post-nudge runs before next cooldown multiple; returns `None`.
7. `STALE_OR_WORKSPACE_EDITED`: `now - last_ts > 1800s` (resets all three streaks) OR an `edit` tool ran in bare `activity_log` since `last_ts` (resets identical-output streak to 1).
8. `RESET_CLEARED`: `/clear` or compaction deleted `command_run_streaks`.

## Transitions

| From | Event / Trigger | Guard | Action | To |
|---|---|---|---|---|
| `UNSEEN` / `STALE_*` | `check(cmd, out, now)` | Valid `CLAUDE_SESSION_ID` & `store_id` (`^[a-zA-Z0-9_-]+$`), `len(out) >= 2` | Insert row: `streak=1`, `fail_streak=1 if fail else 0`, `inline_count=1 if heredoc>=300 else 0` | `ACCUMULATING` |
| `ACCUMULATING` | Same cmd, same output | Not stale, no intervening edit | `streak += 1`, `fail_streak = 0`; fire if `streak >= threshold` | `ACCUMULATING` or `NUDGED_IDENTICAL` |
| `ACCUMULATING` | Same cmd, different output | Not stale | `streak = 1`; if fail `fail_streak += 1`, else `fail_streak = 0`; fire burn if `fail_streak >= 3` | `ACCUMULATING` or `NUDGED_BURN` |
| `ACCUMULATING` | Same cmd with heredoc `>= 300` chars | Not stale, higher-priority nudges false | `inline_count += 1`; fire inline if `inline_count >= 8` | `ACCUMULATING` or `NUDGED_INLINE` |
| `NUDGED_*` | Next matching run before cooldown | `< nudged + repeat_after` | Increment counters, return `None` | `COOLDOWN` |
| `COOLDOWN` | Run reaches cooldown multiple | `>= nudged + repeat_after` | Emit periodic reminder, advance `nudged_*` | `NUDGED_*` |
| Any | `now - last_ts > 1800` | Stale check | Reset all counters | `ACCUMULATING` |
| Any | Edit recorded in bare `activity_log` | `timestamp > last_ts` | Reset identical-output `streak = 1` | `ACCUMULATING` |
| Any | `/clear` or compaction | `reset_context_state()` | Delete `command_run_streaks` | `RESET_CLEARED` |

## State Diagram

```mermaid
stateDiagram-v2
    [*] --> UNSEEN
    UNSEEN --> ACCUMULATING: "first run [streak=1]"
    ACCUMULATING --> NUDGED_IDENTICAL: "same output [streak >= 3 or 6]"
    ACCUMULATING --> NUDGED_BURN: "different failing output [fail_streak >= 3]"
    ACCUMULATING --> NUDGED_INLINE: "heredoc >= 300 chars [inline_count >= 8]"
    NUDGED_IDENTICAL --> COOLDOWN: "next run [< S+3]"
    NUDGED_BURN --> COOLDOWN: "next run [< F+3]"
    NUDGED_INLINE --> COOLDOWN: "next run [< I+8]"
    COOLDOWN --> NUDGED_IDENTICAL: "streak >= S+3"
    COOLDOWN --> ACCUMULATING: "output changed / stale > 1800s / edit in activity_log"
    ACCUMULATING --> RESET_CLEARED: "/clear or compaction"
    RESET_CLEARED --> ACCUMULATING: "next run"
```

## Invariants
- **I-TG1 (Nudge-only, never denies)**: `check()` returns an optional nudge string or `None`; it never blocks or modifies command execution.
- **I-TG2 (Strict priority, at most one nudge)**: Priority order is strictly `identical > burn > inline-script`; at most one nudge line is returned per call.
- **I-TG3 (Redaction before persistence)**: `safe_command = _redact_credentials(normalized, command=True)[:500]` is persisted; raw credentials in command lines never reach SQLite.
- **I-TG4 (Prompt-injection safe label)**: `_sanitize_label` strips backticks and collapses newlines before formatting the nudge.
- **I-TG5 (Invalid session ID rejected)**: Invalid `CLAUDE_SESSION_ID` or `store_id` returns `None` immediately rather than silently creating ephemeral fallback DBs.
- **I-TG6 (Subagent isolation with shared workspace edit visibility)**: Streaks live in `SessionStore(store_id)` while edit detection queries bare `SessionStore(session_id)`'s `activity_log`.
- **I-TG7 (Atomic streak read-modify-write)**: Concurrent runs of the same command serialize their read-compute-upsert without dropping increments; if `BEGIN IMMEDIATE` fails under contention, `_atomic_streak_upsert` executes a single-statement SQL `INSERT ... ON CONFLICT(command_hash) DO UPDATE` against the live committed row. (**Fixed in D13.**)

## Crash Behavior at Each Write Step
1. **Crash before `upsert_command_streak` commits**: SQLite rolls back; prior streak row stands.
2. **Crash if `BEGIN IMMEDIATE` succeeded but an exception occurs before `upsert_command_streak`**: `store.close()` closes the connection, rolling back the uncommitted transaction cleanly.

## Concurrency Behavior
- **Two sessions / main vs. subagent**: Separate DB files (`<store_id>.db`), zero contention.
- **Two concurrent Bash PostToolUse hooks in same session**: `thrash_guard.check` acquires `BEGIN IMMEDIATE` before reading `prior`; if `BEGIN IMMEDIATE` fails under contention, it falls back to `_atomic_streak_upsert` (single-statement SQL `ON CONFLICT DO UPDATE`) so no concurrent increment is lost (**Fixed in D13**).

## Lifecycle Events
- **`/clear` & compaction**: `SessionStore.reset_context_state()` deletes `command_run_streaks` in the same transaction as `file_reads`.
- **`SessionEnd`**: Preserved in session DB until age sweep.
- **`uninstall`**: Preserved by `cleanup`; purged on full wipe.

## Recovery
Self-healing via 1,800s staleness window, workspace edit resets, and `/clear`/compaction resets.

## Defects & Verification
- **D13 (FIXED)**: When `BEGIN IMMEDIATE` fails under lock contention, `thrash_guard.check` executes `_atomic_streak_upsert` (`INSERT ... ON CONFLICT(command_hash) DO UPDATE`) against the live committed row instead of an unlocked `INSERT OR REPLACE`. Verified by passing regression test `test_defect_d13_unlocked_rmw_when_begin_immediate_fails` in [test_state_machine_thrash_guard.py](../../tests/test_state_machine_thrash_guard.py).
