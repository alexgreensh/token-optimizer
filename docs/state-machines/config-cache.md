# Config Cache & Guarded Config Mutation (`config-cache`)

## Overview & Storage
- **Owner modules**: `skills/token-optimizer/scripts/_measure/config_cache.py`, `skills/token-optimizer/scripts/_measure/lifecycle.py` (`_config_lock`, `_write_config_flag`), `skills/token-optimizer/scripts/plugin_env.py` (`_safe_load_json`, `_load_version`, `is_v5_flag_enabled`), `skills/token-optimizer/scripts/config_mutation.py` (`mutate_config`, `dashboard_snapshot`).
- **File path patterns**:
  - Config file: `<plugin_data>/config/config.json` or `<runtime_home>/token-optimizer/config.json`.
  - Write lease: `<config_dir>/.config.lease` (`LeaseLock`, `acquire_timeout=0.075`, `reclaim_released=True`).
  - Temp file: `<config_dir>/.config-<rand>.json`.
  - In-process caches: `config_cache._cache` (single-entry dict keyed by `(str(path), st_dev, st_ino, st_mtime_ns, st_size)`), `plugin_env._load_version` (`lru_cache(maxsize=8)` keyed by `(path, (st_dev, st_ino, st_size, st_mtime_ns, st_ctime_ns))`).
  - ContextVars: `_tier` (`status_bar_pricing_tier`), `_skip_scan` (`status_bar_skip_cache_scan`).
- **Writers**: `lifecycle._write_config_flag`, `config_cache.clear`, `config_cache.read` (populates `_cache`).
- **Readers**: `config_cache.read`, `config_cache.approval_path`, `config_cache.check_path`, `plugin_env.is_v5_flag_enabled`.
- **Hooks touching it**: Every hook reading v5 feature flags (`PreToolUse`, `PostToolUse`, `SessionStart`, `UserPromptSubmit`, `Stop`) and CLI/dashboard toggles.

## States
1. `EMPTY`: `_cache` has no entry.
2. `CACHED_FRESH`: `_cache` holds a parsed dict matching the current file's `(path, mtime_ns, size)` AND real file content.
3. `CACHED_STALE`: Unreachable since **D4** added `(st_dev, st_ino)` to the cache key.
4. `INVALIDATED`: `config_cache.clear()` ran (or read encountered `OSError`/`ValueError`/`TypeError`), returning `_cache` to `EMPTY`.
5. `ON_DISK_VALID`: `config.json` is a regular JSON object file.
6. `ON_DISK_CORRUPT`: `config.json` contains malformed JSON or invalid UTF-8 bytes.
7. `ON_DISK_UNSUPPORTED`: `config.json` is a symlink or directory (`approval_path` raises `Changed`).

## Transitions

| From | Event / Trigger | Guard | Action | To |
|---|---|---|---|---|
| `EMPTY` | `config_cache.read(path, json)` | Regular readable JSON dict | Stat, load, store under `(str(path), mtime_ns, size)`, return `deepcopy` | `CACHED_FRESH` |
| `CACHED_FRESH` | `config_cache.read(path, json)` | Same `(str(path), mtime_ns, size)` | Return `deepcopy(_cache[key])` without re-reading disk | `CACHED_FRESH` |
| `CACHED_FRESH` | File replaced with new size or mtime | Key misses `_cache` | Clear `_cache`, re-read disk, store new key | `CACHED_FRESH` |
| `CACHED_FRESH` | `_write_config_flag(key, value)` | Acquires `.config.lease`, writes temp + `os.replace` | Calls `config_cache.clear()` | `EMPTY` |
| `CACHED_FRESH` | `config_cache.read` on missing/corrupt file | `OSError` / `ValueError` / `TypeError` | Calls `clear()`, returns `{}` | `EMPTY` |
| `ON_DISK_VALID` | `approval_path(facade)` | Regular file, valid JSON object with unique keys | Returns resolved path string | `ON_DISK_VALID` |
| `ON_DISK_UNSUPPORTED` / `ON_DISK_CORRUPT` | `approval_path(facade)` | Symlink, non-file, duplicate keys, or invalid JSON | Raises `config_cache.Changed` | Unchanged |

## State Diagram

```mermaid
stateDiagram-v2
    [*] --> EMPTY
    EMPTY --> CACHED_FRESH: "read() [valid JSON]"
    CACHED_FRESH --> CACHED_FRESH: "read() [stat key hit]"
    CACHED_FRESH --> EMPTY: "clear() or _write_config_flag() or read error"
    CACHED_FRESH --> CACHED_STALE: "external same-size same-mtime replace (D4)"
```

## Invariants
- **I-CC1 (Isolation of returned objects)**: `config_cache.read` returns `copy.deepcopy`, so mutating the returned dict never mutates the cached value.
- **I-CC2 (Linearizable reads after replace)**: A `read()` starting after a completed atomic file replacement observes the new file content via `(st_dev, st_ino, st_mtime_ns, st_size)`. (**Fixed in D4.**)
- **I-CC3 (No clobber of corrupt config)**: `_write_config_flag` never overwrites corrupt/non-UTF-8/non-dict/symlink `config.json` (returns `False` on corrupt/non-dict/symlink/unreadable; raises `UnicodeDecodeError` while leaving the file untouched on invalid UTF-8 per `test_config_write_unlocked_race`). (**Fixed in D5.**)
- **I-CC4 (Duplicate-key & symlink rejection for guarded mutations)**: `approval_path` rejects symlinks, non-files, non-dict JSON, and duplicate keys (`_unique_object`).
- **I-CC5 (Single-entry bounded memory)**: `_cache` clears before inserting a new key so memory stays O(1).

## Crash Behavior at Each Write Step
1. **Crash before `os.replace` in `_write_config_flag`**: Temp `.config-*.json` is removed by `finally` (or left orphaned on SIGKILL); `config.json` stays intact.
2. **Crash during `os.replace` or power loss**: `_write_config_flag` flushes and `os.fsync`s the temp file before `os.replace` and `os.fsync`s the parent directory after rename (**Fixed in D14**).
3. **Callable updater race**: When `callable(value)` is passed to `_write_config_flag`, it checks `config_cache.raw(CONFIG_PATH) != held` before `os.replace` and aborts if the lease expired and another writer saved.

## Concurrency Behavior
- **Two writers (`_write_config_flag`)**: Serialized by `.config.lease` (`acquire_timeout=0.075`, `reclaim_released=True`). Contenders that time out skip the write silently.
- **Two threads calling `config_cache.read`**: Serialized by `threading.Lock` (`_lock`), though `path.stat()` executes outside `_lock`.
- **Two sessions**: Share one `config.json`; `plugin_env._safe_load_json` uses `(st_dev, st_ino, st_size, st_mtime_ns, st_ctime_ns)` inside hooks only.

## Lifecycle Events
- **`/clear`, compaction, `SessionEnd`**: Untouched; config persists across sessions.
- **`uninstall`**: `cleanup` leaves `config.json` intact (retained user preferences); full wipe removes it.

## Recovery
Call `config_cache.clear()` in long-lived processes (daemon/tests) or restart the process. If `config.json` is damaged, repair or delete it manually (next valid write recreates it cleanly).

## Defects & Verification
- **D4 (FIXED)**: `config_cache.read` now keys on `(str(path), stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_size)`. Verified by passing regression test `test_defect_d4_stale_read_on_same_size_same_mtime_atomic_replace` in [test_state_machine_config_cache.py](../../tests/test_state_machine_config_cache.py).
- **D5 (FIXED)**: `_write_config_flag` fails closed without overwriting `config.json` (returns `False` on corrupt JSON, non-dict JSON, symlink, or unreadable file; propagates `UnicodeDecodeError` while leaving bytes intact on invalid UTF-8 per `test_config_write_unlocked_race`). Verified by passing regression test `test_defect_d5_write_config_flag_corrupt_clobber_and_invalid_utf8` in [test_state_machine_config_cache.py](../../tests/test_state_machine_config_cache.py).
- **D14 (FIXED)**: `_write_config_flag` now `os.fsync`s both the temp file and parent directory around `os.replace`.
