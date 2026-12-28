# Tool-Result Archive & Retention (`tool-archive`)

## Overview & Storage
- **Owner modules**: `skills/token-optimizer/scripts/archive_result.py`, `skills/token-optimizer/scripts/archive_retention.py`, `skills/token-optimizer/scripts/archive_verify.py`, `skills/token-optimizer/scripts/_measure/archive_proof.py`, `skills/token-optimizer/scripts/refetch_fingerprint.py`.
- **File path patterns**:
  - Per-session archive dir: `<SNAPSHOT_DIR>/tool-archive/<sid>/` (0o700).
  - Archived entry: `<SNAPSHOT_DIR>/tool-archive/<sid>/<key>.json` (0o600; key matches `^[a-zA-Z0-9_][a-zA-Z0-9_-]{0,127}$`).
  - Session manifest: `<SNAPSHOT_DIR>/tool-archive/<sid>/manifest.jsonl` (0o600, append-only JSONL).
  - Session activity heartbeat: `<SNAPSHOT_DIR>/tool-archive/<sid>/.active` (0o600).
  - Per-session lock: `<SNAPSHOT_DIR>/tool-archive/.locks/.<sid>.lease` (`LeaseLock`, `cohort_throttle=False`, `durable=False`).
  - Aggregate cleanup lock & usage cache: `<SNAPSHOT_DIR>/.archive-cleanup.lease`, `<SNAPSHOT_DIR>/.archive-cleanup.last` (`[stamp, total_files, total_bytes]`, 60s interval).
- **Writers**: `archive_result.archive_result`, `archive_original`, `archive_retention.write_protected_entry`, `prune_session_entries`, `cleanup_old_archives`, `cleanup_archives_if_due`.
- **Readers**: `archive_result.archive_entry_exists`, `measure.py expand`, `refetch_guard`, `archive_verify`.
- **Hooks touching it**: `PostToolUse` (Bash/PowerShell/Read/Glob/Grep/Agent/MCP), `PreToolUse:Read` (first-read preserve), `SessionEnd` flush (`cleanup_old_archives`).

## States
### Session Archive Directory
1. `ABSENT`: `tool-archive/<sid>/` does not exist.
2. `ACTIVE`: Directory exists with `.active` heartbeat mtime `<= 24h` (default `ACTIVE_GRACE_SECONDS_DEFAULT = 86400`); directory is never `rmtree`'d, only unreferenced entries pruned.
3. `INACTIVE`: `.active` mtime `> 24h`; eligible for aggregate cap eviction.
4. `EXPIRED`: Directory mtime `< now - retention_hours * 3600` (default 168h) and not active; eligible for full `shutil.rmtree`.
5. `PRUNED`: Directory removed and index dropped.

### Archive Entry (`<key>.json`)
1. `NONE`: File does not exist.
2. `UNREFERENCED`: Regular file with `"protected": false` (silent archive, no pointer delivered to model); reclaimable under age/file/byte caps.
3. `PROTECTED`: Regular file with `"protected": true` (or MCP pinned key); protected from eviction while session is active so every pointer handed to the model resolves.
4. `CONFLICT_OR_UNSAFE`: Symlink, hard-linked (`st_nlink > 1`), unreadable (`unknown`), or protected entry with different content; writer declines and serves raw.

### Proof of a credit (`archive_verifications.verdict`)
1. `OPEN` (`NULL`): recorded, not judged yet. Never counted, and the total reads "still checking" while the last pass left one over.
2. `pointer`: the transcript shows the short version. The only state that is counted.
3. `full`: the transcript shows the whole result. Not counted.
4. `absent`: every file of the session was read to the end and shows neither.
5. `gone`: the session has no transcript any more. It cannot be proven, so it is not counted.
6. `unreadable`: a file of the session could not be read on three different days, or it is a compressed Codex log and nothing on the computer can unpack it. Not counted.
7. `unknown`: written by versions that gave up after 24 hours. Treated as `OPEN` once, then settled.

`archive_verify.reconcile` judges rows younger than a day from the end of the transcript. `archive_proof.search` judges the rest from the main file and every subagent file, each file read once per pass, line by line. A pass runs at most once an hour across processes (`archive_proof_pass` in `token_optimizer_meta`), after ten minutes when the last one left something over or was stopped, and never twice within an hour in one process. Only a page or report build searches in full; the session-end worker takes a small share (`SHORT_BYTES`) that does not hold up a full pass, and collecting or reading never searches. The upgrade drain settles everything when a version starts one; 5.13.89 does not. A file that cannot be read leaves its rows `OPEN` and notes the day (`archive_proof_failed`); time alone never settles a row. Readers call only those rows open that the last pass left over, so a row turning a day old between two builds hides no total.

## Transitions

| From | Event / Trigger | Guard | Action | To |
|---|---|---|---|---|
| `ABSENT` | `archive_original` / `archive_result` | Acquires `.{sid}.lease` + aggregate `.archive-cleanup.lease` capacity reservation | Redact credentials, write temp + `chmod 0o600` + `os.replace`, append `manifest.jsonl`, touch `.active`, verify on disk | `ACTIVE` + `PROTECTED` (or `UNREFERENCED`) |
| `PROTECTED` | Replay same key with identical response | `entry_conflict_status == "identical_protected"` | Reuse existing entry without clobbering | `PROTECTED` |
| `PROTECTED` | Write same key with different response | `entry_conflict_status == "conflict_protected"` | Decline write, serve raw | `PROTECTED` (unchanged) |
| `ACTIVE` | `cleanup_old_archives` / cap pressure | Entry is `UNREFERENCED` and (expired or needed for headroom) | Unlink oldest unreferenced entries, rewrite `manifest.jsonl` atomically under session lease | `ACTIVE` |
| `ACTIVE` | No writes for `> 24h` | `time() - lstat(.active).st_mtime > grace` | Heartbeat expires | `INACTIVE` |
| `INACTIVE` | `cleanup_old_archives` | `mtime < cutoff` or aggregate cap exceeded; acquires `.{sid}.lease` and re-checks `not session_is_active` | `shutil.rmtree(session_dir)` + drop index | `PRUNED` |

## State Diagram

```mermaid
stateDiagram-v2
    [*] --> ABSENT
    ABSENT --> ACTIVE: "write_entry_leased() [reserve capacity + touch .active]"
    ACTIVE --> ACTIVE: "write protected/unreferenced or prune unreferenced entries"
    ACTIVE --> INACTIVE: ".active mtime > 24h"
    INACTIVE --> ACTIVE: "new archive write touches .active"
    INACTIVE --> EXPIRED: "dir mtime < cutoff"
    INACTIVE --> PRUNED: "cap pressure -> lock + recheck + rmtree"
    EXPIRED --> PRUNED: "cleanup_old_archives -> lock + recheck + rmtree"
    PRUNED --> [*]
```

## Invariants
- **I-TA1 (Redaction before disk)**: Every archive entry passes through `_redact_credentials(content)` before serialization; raw secrets never hit `<key>.json`.
- **I-TA2 (Delivered pointers always resolve while active)**: `prune_session_entries` only unlinks entries where `classify_entry_protection(path) == "unprotected"` and skips all pinned MCP keys and `"protected": true` entries; active directories are never `rmtree`'d.
- **I-TA3 (Capacity enforcement fails open to raw)**: When aggregate file (1,000) or byte (100 MiB) caps cannot be satisfied after pruning unreferenced entries, new archive writes are declined and the caller serves raw instead of evicting protected pointers.
- **I-TA4 (No symlink/hardlink overwrite)**: `_atomic_write_json`, `_append_manifest_line`, and `entry_conflict_status` reject symlinks and `st_nlink > 1`.
- **I-TA5 (Manifest convergence)**: `prune_session_entries` rewrites `manifest.jsonl` atomically to the exact retained set of `*.json` stems inside the same session lease.
- **I-TA7 (No verdict without a search)**: `archive_proof` writes `absent` only after all of a session's files were read to the end, never inside a hook, and one shown result proves at most one row. Codex logs carry no call ids: a row counts when a result of the short size stands within 20 seconds of it, each row by itself. A log that cannot be read decides nothing.
- **I-TA6 (Private permissions)**: Archive dirs are 0o700; entries, manifests, and `.active` are 0o600.

## Crash Behavior at Each Write Step
1. **Crash during `_atomic_write_json` before `os.replace`**: Temp `.<key>.json.*.tmp` is unlinked in `except` on failure so no partial JSON is published. `os.fsync` is intentionally omitted on this synchronous PostToolUse hot path (`test_mcp_publication_never_forces_temporary_files_to_disk`); the replacement pointer is emitted only after `os.replace` completes, so power loss never delivers a dangling pointer.
2. **Crash after entry write, before manifest append / verification**: Rollback helper `_rollback_entry` restores prior bytes or unlinks the new file on caught errors; on SIGKILL, entry exists without manifest line (harmless: `expand` still works, `refetch_guard` ignores it).
3. **Crash holding `.{sid}.lease` or `.archive-cleanup.lease`**: Reclaimed after `lease_seconds + reclaim_grace` (10.25s); orphan candidates swept after 10.25s and reclaim claims after 300s by `sweep_stale_lock_candidates`.
4. **Crash during `.archive-cleanup.last` update**: Next cleanup sees missing/stale cache and recomputes exact usage from disk.

## Concurrency Behavior
- **Two sessions**: Separate `<sid>/` dirs and `.{sid}.lease` files; aggregate capacity reservation serializes on `.archive-cleanup.lease` (`acquire_timeout=0`, `cohort_throttle=False`).
- **Writer vs. Pruner in same session**: Serialized by `.{sid}.lease`. Pruner uses `acquire_timeout=0` (skips busy sessions) and re-checks `session_is_active` after acquiring the lease.

## Lifecycle Events
- **`/clear` & compaction**: Archive entries survive (they belong to the session, not the context window); `.context-reset-<sid>` restarts `refetch_guard`'s repeat window without deleting archived data.
- **`SessionEnd`**: Flush worker invokes `cleanup_old_archives()`.
- **`uninstall`**: Preserved by `cleanup`; purged on full data wipe.

## Recovery
Self-healing via `cleanup_old_archives` and `sweep_stale_lock_candidates`. Deleting `.archive-cleanup.last` forces an exact disk usage recount on next write.

## Defects & Verification
- Verified by [test_state_machine_tool_archive.py](../../tests/test_state_machine_tool_archive.py) and, for the proof of a credit, [test_archive_proof.py](../../tests/test_archive_proof.py).
- **D14 exception**: `archive_result._atomic_write_json` intentionally omits `os.fsync` to honor the PostToolUse hot-path contract (`tests/test_mcp_recovery_contract.py::test_mcp_publication_never_forces_temporary_files_to_disk`); see [DEFECTS.md](DEFECTS.md#d14-rank-17-p3-atomic-jsontoml-writers-omit-osfsync-on-temp-file-and-parent-directory).
