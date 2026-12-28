# Cursor Bridge State (`bridge-cursor`)

## Overview & Storage
- **Owner modules**: `skills/token-optimizer/scripts/cursor_hook_bridge.py`, `skills/token-optimizer/scripts/cursor_bridge_rollup.py`, `skills/token-optimizer/scripts/cursor_read_cache.py`, `skills/token-optimizer/scripts/cursor_bridge_rewrite.py`, `skills/token-optimizer/scripts/cursor_bridge_checkpoint.py`, `skills/token-optimizer/scripts/cursor_install.py`.
- **File path patterns**:
  - Per-session tally: `<cursor_home>/token-optimizer/sessions/<sid>.json` (atomic via `codex_io.atomic_write_json(..., replace_symlink=True)`).
  - Session & rollup locks: `<cursor_home>/token-optimizer/.locks/<sid>.lock`, `.locks/.stop-rollup.lock` (`LeaseLock`, `durable=False`).
  - Stop rollup throttle: `<cursor_home>/token-optimizer/.stop-rollup-last.json` (`{"last": epoch}`, 120s window).
  - Observed-events ledger: `<cursor_home>/token-optimizer/observed-events.jsonl` (0o600, `O_APPEND|O_NOFOLLOW`).
  - Cursor read cache: `<cursor_home>/token-optimizer/read-cache.json` (mode config), `read-fingerprints/<sid>.json` (max 200 entries / 512 KiB), `read-fingerprints/<sid>.epoch`, `read-fingerprints/.<sid>.lock`.
  - Pending shell rewrites: `<cursor_home>/token-optimizer/pending-rewrites/<sid>--<tuid>.json`.
  - Restore context & locator: `<cursor_home>/token-optimizer/restore-context/`, `<plugin>/measure-path`.
- **Writers**: `cursor_hook_bridge._update_tally/_claim_restore/_record_observed`, `cursor_bridge_rollup._stop_rollup_due_locked`, `cursor_read_cache.evaluate/confirm_read/clear_session_reads`, `cursor_bridge_rewrite._stage_pending_rewrite/_classify_rewrite`.
- **Readers**: `cursor_hook_bridge`, `cursor_read_cache`, `cursor_doctor`, `cursor_statusline`, `cursor_state`.
- **Hooks touching it**: Cursor `sessionStart`, `preToolUse`, `postToolUse`, `preCompact`, `stop`, `sessionEnd`.

## States
### 1. Session Tally (`sessions/<sid>.json`)
1. `ABSENT`: No tally file.
2. `ACTIVE`: Tally exists with `final=False`, accumulating `turns`, `tool_calls`, `models`, `compactions`, `nudge_level` (0 -> 1 at 30 calls -> 2 at 80 calls).
3. `RESTORE_PENDING`: `preCompact` captured a checkpoint and set `restore_pending=True`, `compact_checkpoint=<path>`.
4. `RESTORE_CLAIMED`: Exactly one `postToolUse` atomically popped `restore_pending: True -> False` inside `_session_lock` and emitted the bounded checkpoint.
5. `FINAL`: `sessionEnd` marked `final=True, end_reason=<reason>`. Reopens to `ACTIVE` if a non-terminal event arrives later (resumed IDE composer).

### 2. Cursor Read Cache Entry (`read-fingerprints/<sid>.json`, keyed by `sha256(agent_id):sha256(file_path)`)
1. `UNREAD`: No entry for key (or `store["epoch"] != _epoch(sid)`).
2. `STAGED_PENDING`: `preToolUse:Read` staged `pending: {hash, size, ts, tool_use_id, content?}` (first read or changed file).
3. `CONFIRMED`: `postToolUse:Read` verified matching `tool_use_id` AND unchanged file hash, promoting `pending` to active entry.
4. `DENY_STREAK`: In `soft_block` mode, unchanged re-read increments `denies` (`1..3`); at `denies > 3` degrades to `warn` (bounded escape).
5. `EPOCH_CLEARED`: `preCompact` calls `clear_session_reads(sid)`, atomically replacing `<sid>.epoch` with a fresh 32-hex nonce (or unlinking `<sid>.json` under lock if epoch write fails).

### 3. Stop Rollup Throttle (`.stop-rollup-last.json`)
`DUE` -> `THROTTLED_120S` (serialized by `.stop-rollup.lock`; fails closed if `.stop-rollup-last.json` write fails).

## Transitions

| From | Event / Trigger | Guard | Action | To |
|---|---|---|---|---|
| `ABSENT` | `sessionStart` | Valid `sid` | Sweep stale locks (7d), init tally, inject workspace restore if no active sibling (`< 600s`) | `ACTIVE` |
| `ACTIVE` | `postToolUse` | `_session_lock` acquired | Increment `tool_calls`, bump `nudge_level` inside same RMW | `ACTIVE` |
| `ACTIVE` | `preCompact` | Checkpoint captured | `clear_session_reads(sid)`, append compaction record, set `restore_pending=True` | `RESTORE_PENDING` |
| `RESTORE_PENDING` | `postToolUse` | `_claim_restore` pops `restore_pending` under `_session_lock` | Emit bounded checkpoint once | `RESTORE_CLAIMED` (`ACTIVE`) |
| `ACTIVE` | `sessionEnd` | - | Set `final=True`, spawn unthrottled rollup + dashboard | `FINAL` |
| `FINAL` | Any non-terminal hook | Reopened composer | Set `final=False, end_reason=""` | `ACTIVE` |
| `UNREAD` | `preToolUse:Read` | Eligible code file, Cursor owns channel (KTD9) | Stage `pending` under `_store_lock` | `STAGED_PENDING` |
| `STAGED_PENDING` | `postToolUse:Read` (`confirm_read`) | `tool_use_id` and current file hash match `pending` | Promote `pending` to committed entry | `CONFIRMED` |
| `CONFIRMED` | `preCompact` (`clear_session_reads`) | Always | Atomic replace `<sid>.epoch` with new random token | `EPOCH_CLEARED` |

## State Diagram

```mermaid
stateDiagram-v2
    [*] --> ABSENT
    ABSENT --> ACTIVE: "sessionStart / first hook"
    ACTIVE --> RESTORE_PENDING: "preCompact [checkpoint captured]"
    RESTORE_PENDING --> ACTIVE: "postToolUse [_claim_restore pops flag once]"
    ACTIVE --> FINAL: "sessionEnd [final=True]"
    FINAL --> ACTIVE: "non-terminal hook [reopened composer]"
```

```mermaid
stateDiagram-v2
    [*] --> UNREAD
    UNREAD --> STAGED_PENDING: "preToolUse:Read [first read]"
    STAGED_PENDING --> CONFIRMED: "postToolUse:Read [confirm_read hash+id match]"
    CONFIRMED --> STAGED_PENDING: "preToolUse:Read [file changed]"
    CONFIRMED --> DENY_STREAK: "preToolUse:Read [soft_block unchanged, denies<=3]"
    DENY_STREAK --> CONFIRMED: "denies > 3 [degrades to warn]"
    CONFIRMED --> EPOCH_CLEARED: "preCompact [clear_session_reads advances .epoch]"
    EPOCH_CLEARED --> UNREAD: "next _load_store sees epoch mismatch"
```

## Invariants
- **I-BC1 (At-most-once compact restore emit)**: `_claim_restore` checks and clears `restore_pending` inside a single `_session_lock` RMW so concurrent `postToolUse` hooks never both emit.
- **I-BC2 (Fail-closed stop rollup throttle)**: `_stop_rollup_due_locked` returns `False` if `_atomic_write_json` fails (prevents spawn storm on read-only/full disk).
- **I-BC3 (No raw paths or secrets in fingerprint store)**: Keys are `sha256(agent):sha256(path)`; cached content passes through `_redact_for_storage` (fail-closed to hash-only); legacy raw-path keys are dropped on load.
- **I-BC4 (Symlink replacement safety)**: All data-dir JSON writes pass `replace_symlink=True` and `_load_tally`/`_epoch`/`_load_store` reject symlinks.
- **I-BC5 (Paired rewrite accounting)**: `postToolUse` classifies Shell rewrites (`honoured`/`ignored`) only by byte-for-byte comparison against the staged `pending-rewrites/<sid>--<tuid>.json` file, then unlinks it.
- **I-BC6 (Complete stale lock sweep)**: `_sweep_stale_locks` cleans all aged LeaseLock artifacts (`*.lock`, `.*.lock.candidate-*`, `.*.lock.reclaim-*`, `.*.lock.stale-*`). (**Fixed in D12.**)

## Crash Behavior at Each Write Step
1. **Crash during `_update_tally` / `_save_store`**: Atomic `os.replace` with `os.fsync` on temp file and parent dir ensures prior JSON stays durable (**Fixed in D14**).
2. **Crash holding `.locks/<sid>.lock` or `.stop-rollup.lock`**: Reclaimed after lease expiry; any crash-abandoned `.candidate-*`, `.reclaim-*`, or `.stale-*` artifacts are swept after `_STALE_LOCK_SECS` (**Fixed in D12**).
3. **Crash leaving corrupt `read-fingerprints/<sid>.json`**: `_load_store` raises `ValueError` (caught by `evaluate()` -> returns `None`, fail-open), leaving read cache inert for that session until `preCompact` advances `.epoch` (or manual delete).

## Concurrency Behavior
- **Two sessions**: Disjoint `<sid>.json`, `<sid>.lock`, and `read-fingerprints/<sid>.json`.
- **Two concurrent `stop` hooks**: Serialized by `.locks/.stop-rollup.lock` (`acquire_timeout=0.5`); loser returns `False` and skips duplicate spawn.
- **Two concurrent `postToolUse` hooks in one session**: Serialized by `.locks/<sid>.lock` (`cohort_throttle=False, reclaim_released=True`); `nudge_level` and `_claim_restore` run inside the lock.

## Lifecycle Events
- **`/clear` & compaction**: `preCompact` calls `clear_session_reads(sid)` (rotates `.epoch`) and captures a checkpoint.
- **`SessionEnd`**: Marks tally `final=True` and spawns unthrottled `cursor-rollup` + `dashboard`.
- **`uninstall`**: `TOKEN_OPTIMIZER_RUNTIME=cursor python3 measure.py cursor-uninstall` strips hooks from `~/.cursor/hooks.json` and removes `<cursor>/token-optimizer/plugin/`; `sessions/`, `restore-context/`, and `observed-events.jsonl` stay preserved until manual purge.

## Recovery
Delete `<cursor>/token-optimizer/read-fingerprints/<sid>.json` or `.stop-rollup-last.json` to reset cleanly. Sweep `.locks/` manually if crash-leaked `.reclaim-*` files accumulate (**D12**).

## Defects & Verification
- **D12 (FIXED)**: `cursor_bridge_rollup._sweep_stale_locks` now sweeps `*.lock`, `.*.lock.candidate-*`, `.*.lock.reclaim-*`, and `.*.lock.stale-*`. Verified by passing regression test `test_defect_d12_sweep_stale_locks_misses_reclaim_artifacts` in [test_state_machine_bridge_cursor.py](../../tests/test_state_machine_bridge_cursor.py).
- **D14 (FIXED)**: `cursor_read_cache` and `codex_io.atomic_write` now `os.fsync` temp files and parent dirs around `os.replace`.
