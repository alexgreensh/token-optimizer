# Settings.json Atomic Write, Backup & Hook Provenance (`settings-write`)

## Overview & Storage
- **Owner modules**: `skills/token-optimizer/scripts/_measure/lifecycle.py` (`_settings_lock`, `_write_settings_atomic`, `_write_settings_atomic_locked`, `_merge_concurrent_settings`, `_settings_write_guard`), `skills/token-optimizer/scripts/config_mutation.py` (`mutate_config`, `move_mcp`), `skills/token-optimizer/scripts/settings_backup.py`, `skills/token-optimizer/scripts/hook_provenance.py` (`Provenance`, `record_written`, `_update`, `_queue`, `_merge_pending`).
- **File path patterns**:
  - Target config: `<claude_home>/settings.json` (written through symlinks to preserve dotfiles managers).
  - Lease lock: `<claude_home>/.settings.lease`.
  - Provenance ledger: `<config_dir>/settings_heal/hook_provenance.json`.
  - Provenance OS lock: `<config_dir>/settings_heal/hook_provenance.json.flock`.
  - Provenance pending queue: `<config_dir>/settings_heal/hook_provenance.json.pending/<64hex>`.
  - Highwater backup & audit log: `<config_dir>/settings_heal/highwater.json`, `highwater.meta.json`, `heal_log.jsonl`.
  - Lease denial audit: `<daemon_log_dir>/settings-lease-denials.log`.
- **Writers**: `lifecycle._write_settings_atomic`, `config_mutation.mutate_config`, `hook_provenance.record_written`/`record_rewrites`/`record_cloud_write`, `settings_backup`.
- **Readers**: `lifecycle._read_settings_json_checked`, `hook_provenance.load_ledger`/`Provenance.from_facade`.
- **Hooks touching it**: `SessionStart` (`ensure-health` self-heal), `UserPromptSubmit` / `PostToolUse` (non-plugin quality-bar self-heal), CLI `setup-*` and `cleanup`.

## States
### Settings Write Transaction
1. `IDLE`: No write in progress.
2. `LEASE_HELD`: `.settings.lease` held (`acquire_timeout=2.0` user-initiated, `0.075` hook).
3. `MERGED_CHECKED`: Fresh disk read merged with caller delta (`_merge_concurrent_settings`) and approved by `_settings_write_guard` (no unintended key loss).
4. `IDENTITY_CHANGED`: On-disk `(mtime_ns, size, ino)` or symlink target changed between read and `os.replace`; write aborted without replacing, caller retries merge.
5. `REFUSED`: `_settings_write_guard` rejected key-loss or invalid payload; `last_refusal` recorded, disk untouched.
6. `COMMITTED`: `os.replace(tmp, dest)` succeeded, preserving mode and line endings (`\r\n` vs `\n`).

### Hook Provenance Ledger (`hook_provenance.json`)
1. `MISSING`: Ledger file absent; `load_ledger` returns `(_empty(), "missing")`, healer proves by shipped templates only.
2. `OK`: Valid v1 ledger; healer proves by shipped templates OR exact context digest in ledger.
3. `QUEUED`: Locked `_update` failed (busy lock or unreadable ledger); record persisted as content-addressed 64-hex JSON file in `.pending/` and merged on next successful `_update`.
4. `CORRUPT`: Ledger unparseable or schema-invalid; `load_ledger` returns `(_empty(), "corrupt")` (template-only); next locked `_update` moves it aside to `hook_provenance.json.corrupt-<ts>` and starts fresh.
5. `UNREADABLE`: Non-regular file (FIFO/dir) or foreign schema version; never overwritten (`status="unreadable"`).

## Transitions

| From | Event / Trigger | Guard | Action | To |
|---|---|---|---|---|
| `IDLE` | `_write_settings_atomic` / `mutate_config` | `.settings.lease` acquired | Snapshot file identity & read fresh JSON | `LEASE_HELD` |
| `IDLE` | Hook write when lease busy | `acquire_timeout=0.075` expires | Log to `settings-lease-denials.log`, change nothing | `IDLE` |
| `LEASE_HELD` | `_settings_write_guard` fails | Unapproved key removal | Set `last_refusal`, abort | `REFUSED` |
| `LEASE_HELD` | Pre-replace identity check fails | File changed under lock | Set `identity_changed=True`, unlink temp, abort | `IDENTITY_CHANGED` |
| `LEASE_HELD` | Pre-replace checks pass | Guard OK + identity matches | `os.replace(tmp, dest)` + record provenance | `COMMITTED` |
| `OK` / `MISSING` | `record_contexts` acquires `.flock` | `status in ("ok", "missing")` | Merge new + `.pending/*`, `_write_atomic` (with `fsync`), unlink merged pending files | `OK` |
| `OK` | `record_contexts` cannot acquire `.flock` | Lock busy | `_queue()` writes content-addressed file with `fsync` + `os.replace` into `.pending/` | `QUEUED` |
| `CORRUPT` | Next locked `_update` | `status == "corrupt"` | `os.replace(ledger, ledger.corrupt-<ts>)`, write fresh merged ledger | `OK` |

## State Diagram

```mermaid
stateDiagram-v2
    [*] --> IDLE
    IDLE --> LEASE_HELD: "acquire .settings.lease"
    LEASE_HELD --> REFUSED: "write_guard rejects key loss"
    LEASE_HELD --> IDENTITY_CHANGED: "expect_identity mismatch"
    LEASE_HELD --> COMMITTED: "guard ok + os.replace"
    IDENTITY_CHANGED --> LEASE_HELD: "re-read and 3-way merge"
    COMMITTED --> IDLE: "release lease + record_written"
    REFUSED --> IDLE: "release lease"
```

## Invariants
- **I-SW1 (No key loss)**: `_settings_write_guard` refuses any write that drops keys not listed in `allow_removing_keys`.
- **I-SW2 (Exact-context deletion proof)**: `Provenance.verdict_entry` returns `REMOVE` ONLY when a malformed hook matches an exact `(event, matcher, type, command)` tuple in shipped templates or the provenance ledger. Unproven malformed entries return `UNPROVEN` (kept).
- **I-SW3 (Symlink preservation)**: `settings.json` writes target `SETTINGS_PATH.resolve()` so dotfiles symlinks are never detached.
- **I-SW4 (Zero lost provenance records under lock contention)**: When `.flock` is busy, `_queue` writes a content-addressed `.pending/<sha256>` file with `fsync` + `os.replace`; the next `_update` folds it in before unlinking.
- **I-SW5 (Foreign version protection)**: A ledger with `version != 1` returns `status="unreadable"` and is never moved aside or overwritten.
- **I-SW6 (Non-regular file protection)**: `_read_regular` uses `stat` + `O_NONBLOCK` + `fstat` so a FIFO or device at the ledger path never hangs a hook.

## Crash Behavior at Each Write Step
1. **Crash in `_write_settings_atomic_locked` before `os.replace`**: Temp `.settings-*.json` is cleaned in `finally` (or left orphaned on SIGKILL); `settings.json` unchanged. Temp file and parent directory are `os.fsync`ed around `os.replace` (**Fixed in D14**).
2. **Crash after `settings.json` replace, before `record_written`**: Settings updated; if the hook was a shipped template, template proof still covers it; if non-template, healer conservatively keeps (`UNPROVEN`).
3. **Crash in `hook_provenance._update` after `_write_atomic` and before unlinking `.pending/*`**: Pending files remain; next `_update` idempotently merges via `setdefault` and unlinks them.

## Concurrency Behavior
- **Two settings writers**: Serialized by `.settings.lease` + three-way `_merge_concurrent_settings` + pre-replace `expect_identity`. Hook writers fail open after 75ms without touching disk.
- **Two provenance writers**: Serialized by kernel `flock`/`msvcrt.locking` on `hook_provenance.json.flock`; loser queues into `.pending/<sha256>` (content-addressed, deduped on retry).

## Lifecycle Events
- **`/clear`, compaction, `SessionEnd`**: Untouched.
- **`uninstall`**: `measure.py cleanup --confirm` backs up `settings.json` and removes only Token Optimizer entries (`statusLine`, owned hooks, appended `compactInstructions`), leaving user keys byte-identical.

## Recovery
If `settings.json` was externally damaged, restore from `settings_heal/highwater.json`. If `hook_provenance.json` is corrupt, the next locked write moves it to `.corrupt-<ts>` and starts fresh while keeping template proofs active.

## Defects & Verification
- Verified by [test_state_machine_settings_write.py](../../tests/test_state_machine_settings_write.py).
- **D14 (FIXED)**: `_write_settings_atomic_locked` (and all other critical atomic JSON/TOML writers) now `os.fsync` the temp file before `os.replace` and parent directory after rename. Verified by passing regression test `test_defect_d14_settings_atomic_write_omits_fsync`.
