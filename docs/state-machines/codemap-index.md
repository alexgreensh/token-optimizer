# Codemap Index & Hint Gate (`codemap-index`)

## Overview & Storage
- **Owner modules**: `skills/token-optimizer/scripts/codemap_hint.py`, `skills/token-optimizer/scripts/codemap_index.py`, `skills/token-optimizer/scripts/codemap.py` (ledger cross-referenced in [trends-cursors.md](trends-cursors.md)).
- **File path patterns**:
  - Per-project SQLite code index: `<SNAPSHOT_DIR>/codemap/<sha256(root)[:16]>-bounded-v1.db` (suffix `-bounded-v1.db`, plus `-wal`, `-shm`; tables `meta`, `files`, `defs`, `imports`, `refs`).
  - Build-in-progress marker lock: `<SNAPSHOT_DIR>/codemap/<sha256(root)[:16]>.building`.
  - Per-session once-hint marker: `<SNAPSHOT_DIR>/codemap/hint-<sha256(session_id[:agent_id])>`.
  - Daily legacy-index cleanup throttle: `<SNAPSHOT_DIR>/codemap/.legacy-cleanup-timestamp`.
- **Writers**: `codemap_index.open_synced`, `codemap_index._discard_index_file`, `codemap_hint.warm_index`, `codemap_hint.session_text`, `codemap_hint.cleanup_old_indexes_daily`.
- **Readers**: `codemap_hint.warm_index`, `codemap_hint.hint_text`, `codemap_hint.session_text`, `codemap_index.CodeIndex`, `read_cache._codemap`.
- **Hooks touching it**: `SessionStart` (`session_text`), `SubagentStart` (`subagent_payload` -> `codemap_hint.main`), `PreToolUse:Read` (re-read outline lookup), `SessionEnd` (`cleanup_old_indexes_daily`).

## States
### Per-Project Index (`<hash>-bounded-v1.db` + `<hash>.building`)
1. `INDEX_ABSENT`: Neither `<hash>-bounded-v1.db` nor fresh `<hash>.building` exists.
2. `BUILDING`: `<hash>.building` exists with `mtime < LOCK_FRESH_S` (300 s); detached `codemap.py refresh` is expected to build `<hash>-bounded-v1.db`.
3. `BUILDING_STUCK`: Eliminated (**Fixed in D16**): failed `spawn_detached` immediately unlinks `<hash>.building`.
4. `INDEX_COMPLETE`: `<hash>-bounded-v1.db` exists with `meta.schema == SCHEMA_VERSION ("2")` and `meta.complete == "1"`.
5. `INDEX_CORRUPT_DISCARDED`: Corrupt SQLite DB inside `codemap/` fails open, is unlinked via `_discard_index_file` (with `-wal`/`-shm`), and rebuilt by `open_synced()`.

### Per-Session Hint Dedup (`hint-<sha256>`)
1. `HINT_UNSENT`: `hint-<sha256>` absent; `session_text` atomically creates it via `open("x")` (`O_CREAT | O_EXCL`) and emits the codemap hint.
2. `HINT_SENT_DEDUPED`: `hint-<sha256>` exists; replays return `""`. Aged markers (`> 7 days`) are swept on future `session_text` calls.

### Legacy Index Cleanup (`.legacy-cleanup-timestamp`)
1. `LEGACY_CLEANUP_DUE`: Marker absent or `mtime >= 86400 s` old; acquires non-blocking `flock(LOCK_EX | LOCK_NB)`, bumps `utime`, unlinks up to `OLD_INDEX_CLEANUP_LIMIT` (10) inactive schema-2 DBs older than 7 days via `dir_fd` + `O_NOFOLLOW`.
2. `LEGACY_CLEANUP_COOLDOWN`: Marker `< 24h` old; skips scan immediately.

## Transitions

| From | Event / Trigger | Guard | Action | To |
|---|---|---|---|---|
| `INDEX_ABSENT` | `SessionStart` / `SubagentStart` -> `warm_index(root)` | `v5_codemap` enabled, project has code, no fresh `.building` | Atomically claim `.building` via `O_CREAT \| O_EXCL` (**Fixed in D15**), `spawn_detached(codemap.py refresh)`; unlink `.building` on spawn failure (**Fixed in D16**) | `BUILDING` (or `INDEX_ABSENT` on spawn failure) |
| `BUILDING` | Detached `codemap.py refresh` completes | Within `BUILD_BUDGET_S`/`MAX_FILES`/`MAX_DB_BYTES` | Commit SQLite tables + `meta.complete='1'`, unlink `.building` | `INDEX_COMPLETE` |
| `BUILDING` | Lock ages past `LOCK_FRESH_S` (300 s) | `now - mtime >= 300` | Next `warm_index` overwrites `.building` and respawns | `BUILDING` |
| `INDEX_COMPLETE` | `session_text(hook_input)` | `hint-<sha256>` absent (`open("x")` succeeds) | Create marker, emit `[Token Optimizer] Code map: ...` | `HINT_SENT_DEDUPED` |
| `HINT_SENT_DEDUPED` | Replayed `SessionStart`/`SubagentStart` | `open("x")` raises `FileExistsError` | Return `""` | `HINT_SENT_DEDUPED` |
| `INDEX_CORRUPT_DISCARDED` | `open_synced(root)` on corrupt `.db` | `db.suffix == ".db"` and `db.parent.name == "codemap"` | Unlink DB + `-wal`/`-shm`, recreate schema, sweep files | `INDEX_COMPLETE` |

## State Diagram

```mermaid
stateDiagram-v2
    [*] --> INDEX_ABSENT
    INDEX_ABSENT --> BUILDING: "warm_index() [write .building + spawn]"
    BUILDING --> INDEX_COMPLETE: "codemap.py refresh [meta.complete=1]"
    BUILDING --> BUILDING_STUCK: "spawn_detached fails [D16: .building leaked]"
    BUILDING_STUCK --> BUILDING: "age >= 300s [stale overwrite]"
    INDEX_COMPLETE --> INDEX_CORRUPT_DISCARDED: "SQLite error [_discard_index_file]"
    INDEX_CORRUPT_DISCARDED --> INDEX_COMPLETE: "open_synced() rebuild"

    [*] --> HINT_UNSENT
    HINT_UNSENT --> HINT_SENT_DEDUPED: "session_text() [O_CREAT|O_EXCL hint marker]"
    HINT_SENT_DEDUPED --> HINT_SENT_DEDUPED: "replay [FileExistsError -> empty]"
    HINT_SENT_DEDUPED --> HINT_UNSENT: "later eligible session_text() sweeps marker older than 7 days"
```

## Invariants
- **I-CM1 (Single background indexer per project)**: Concurrent `warm_index()` calls on an absent index claim `.building` atomically via `O_CREAT|O_EXCL` (with inode-verified stale reclaim), spawning at most one detached `codemap.py refresh` process. (**Fixed in D15.**)
- **I-CM2 (Liveness on spawn failure)**: If `spawn_detached()` returns `None` or raises, `warm_index()` immediately unlinks `.building` so subsequent hooks can retry. (**Fixed in D16.**)
- **I-CM3 (At-most-once hint per session/subagent)**: `hint-<sha256>` is created with `open("x")` (`O_CREAT|O_EXCL`), guaranteeing at-most-once hint delivery even under concurrent hooks.
- **I-CM4 (Safe root & discard boundaries)**: Home directory, filesystem root, and non-code directories never index (`_project_root` returns `None`); `_discard_index_file` only unlinks `.db` files directly inside `codemap/`; `_clean_old_indexes` uses `dir_fd` + `O_NOFOLLOW` + inode verification so symlinks can never be followed or unlinked outside `codemap/`.
- **I-CM5 (Fail-open queries)**: Every query or hint error catches exceptions and degrades to `""` / normal reads.

## Crash Behavior at Each Write Step
1. **Failure during `spawn_detached`**: `warm_index()` unlinks `.building` immediately (**Fixed in D16**); a hard `SIGKILL` between claim and spawn self-recovers after 300 s (`LOCK_FRESH_S`).
2. **Crash mid-index build in `open_synced`**: SQLite transaction rolls back; `meta.complete` stays absent/`"0"`, so `session_text` suppresses the hint and the next build resumes cleanly.
3. **Crash leaving corrupt `.db`**: Next `open_synced` catches `sqlite3.DatabaseError`, calls `_discard_index_file`, and rebuilds from scratch.

## Concurrency Behavior
- **Two sessions in different projects**: Disjoint `<hash>-bounded-v1.db`, `<hash>.building`, and `hint-<sha256>` files; daily legacy cleanup serialized via `flock` on `.legacy-cleanup-timestamp`.
- **Two hooks in the same project (`SessionStart` + `SubagentStart`)**: Both `hint-<sha256>` (`open("x")`) and `.building` (`_claim_building_lock` via `O_CREAT|O_EXCL` + hardlink-pin stale reclaim) allow strictly one winner (**Fixed in D15**).

## Lifecycle Events
- **`/clear` & Compaction**: Index `<hash>-bounded-v1.db` is project-scoped and remains valid (re-sweeps changed files on query); `hint-<sha256>` stays scoped to `session_id`.
- **`SessionEnd`**: Runs `cleanup_old_indexes_daily()` (throttled to once per 24 h).
- **`uninstall`**: `<SNAPSHOT_DIR>/codemap/` is preserved by `cleanup` until full data purge.

## Recovery
Deleting `<SNAPSHOT_DIR>/codemap/` is completely safe: indexes rebuild lazily on next `SessionStart` or `codemap` query, and `hint-*` markers recreate cleanly.

## Defects & Verification
- **D15 (FIXED)**: `_claim_building_lock` in `codemap_hint.py` uses `O_CREAT|O_EXCL` + hardlink-pin stale reclaim. Verified by passing regression test `test_defect_d15_warm_index_concurrent_duplicate_spawn` in [test_state_machine_codemap_index.py](../../tests/test_state_machine_codemap_index.py).
- **D16 (FIXED)**: `warm_index()` unlinks `.building` immediately when `spawn_detached` returns `None` or raises. Verified by passing regression test `test_defect_d16_failed_spawn_leaks_building_lock` in [test_state_machine_codemap_index.py](../../tests/test_state_machine_codemap_index.py).
