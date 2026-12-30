# Install Pointer, Plugin Data Identity & Locators (`install-pointer`)

## Overview & Storage
- **Owner modules**: `skills/token-optimizer/scripts/plugin_env.py` (`resolve_plugin_data_dir`, `resolve_claude_plugin_data_env`, `reclaim_orphaned_plugin_data_dirs`), `skills/token-optimizer/scripts/install_reconcile.py` (`detect_and_reconcile`, `reconcile_uninstall`), `skills/token-optimizer/scripts/runtime_env.py` (`_ancestor_negative_cached`, `_store_ancestor_negative`), per-host installers/bridges (`cursor_install.py`, `antigravity_install.py`, `copilot_install.py`, `grok_install.py`, `hermes_install.py`, `devin_install.py`).
- **File path patterns**:
  - Host plugin registry: `<claude_home>/plugins/installed_plugins.json`, `<claude_home>/plugins/known_marketplaces.json`.
  - Active & sibling plugin data roots: `<claude_home>/plugins/data/token-optimizer-<marketplace>/`.
  - Quarantine rename during orphan reclamation: `<claude_home>/plugins/data/.token-optimizer-<mkt>.reclaiming-<pid>-<ms>`.
  - Reclamation audit log: `<active_data>/data/orphan-reclamation.log` (0o600).
  - Dev-symlink shadow backups: `<claude_home>/_backups/token-optimizer/<timestamp>/`.
  - Bridge measure locators: `<bridge_plugin_dir>/measure-path` (one-line path to canonical `measure.py`).
  - Negative ancestor-scan cache: `<XDG_CACHE_HOME|~/.cache>/token-optimizer/ancestor-scan-v2.json` (TTL 120s, max 24 entries, max 8 KB).
  - Devin install pointer & recovery journal: `<devin_data>/install.json`, `<devin_data>/pending-install.json`.
- **Writers**: `install_reconcile`, `plugin_env.reclaim_orphaned_plugin_data_dirs`, `runtime_env._store_ancestor_negative`, host installers.
- **Readers**: `plugin_env.resolve_plugin_data_dir`, `hooks/run.py`, bridge `_locate_measure_py`, `runtime_env.detect_runtime`.
- **Hooks touching it**: Every hook (resolves `SNAPSHOT_DIR` and runtime), `SessionStart` (`ensure-health` -> `detect_and_reconcile`), `SessionEnd` flush (`reclaim_orphaned_plugin_data_dirs`), per-host `Stop` (`_locate_measure_py`).

### Hook installer and host detection records

- Cursor and Grok installer and uninstaller mutations use a hook-path-derived `.to-install.lock` lease base. Acquisition waits up to 5 seconds and a claim lasts 120 seconds. A clean release is immediately reclaimable. A crashed claim can hold until expiry.
- `hooks/fast_dispatch.py` caches a verified negative OpenCode ancestor check in `fast-anc.json` under the user cache directory. It keys the hit to parent and process-group identity, UID, plugin root and config directory. Linux revalidates parent start for hits younger than 300 seconds. The macOS fast hit window is 60 seconds, with parent-start revalidation for renewal before 300 seconds.
- `cloud_kit.py` atomically publishes the opt-in managed fallback `50-token-optimizer-cloud.json`. Reads tolerate an absent or unreadable file. Uninstall removes the drop-in only when it carries the runner marker.

## States
### Plugin-Data Identity (`resolve_plugin_data_dir` & `reclaim_orphaned_plugin_data_dirs`)
1. `DEDICATED_ENV`: `TOKEN_OPTIMIZER_PLUGIN_DATA` points to a real non-symlink subdir strictly under `plugins/data`.
2. `REGISTERED_ACTIVE`: `CLAUDE_PLUGIN_DATA` or `installed_plugins.json` resolves to a declared `token-optimizer-*` identity subdir.
3. `GLOB_FALLBACK`: No registry entry, falls back lexically to first safe `token-optimizer-*` subdir.
4. `LEGACY_BACKUP`: No plugin-data dir; resolves to `<runtime_home>/_backups/token-optimizer`.
5. `ORPHAN_DETECTED`: Sibling `token-optimizer-*` dir not in `installed_plugins.json` and tree mtime `< now - min_age_days` (`>= 7d`).
6. `QUARANTINED`: Orphan atomically renamed to `.<name>.reclaiming-<pid>-<ms>` and revalidated before `rmtree`.
7. `RECLAIMED`: Quarantine deleted and logged to `orphan-reclamation.log`.

### Skill Shadow Reconciler (`install_reconcile.detect_and_reconcile`)
1. `CANONICAL_NOOP`: Single install or symlink matches cache version.
2. `CONFLICT_WARN`: Ambiguous state (two cache versions with no symlink, or cache newer than dev symlink); warns loudly, does not mutate.
3. `RECONCILED`: Dev symlink is strictly newer than stale cache skill; stale cache backed up to `_backups/token-optimizer/<ts>/`, then removed.
4. `ABORTED`: Backup dir unwritable or backup copy failed; zero deletions performed.

### Bridge Locator (`measure-path`)
1. `SIBLING_CHECKOUT`: `measure.py` exists beside the bridge script (dev/test checkout).
2. `LOCATOR_VALID`: `measure-path` names an existing regular non-symlink `measure.py`.
3. `LOCATOR_MISSING_OR_STALE`: Locator missing, symlinked, or target missing; rollups pause cleanly (`None`).

## Transitions

| From | Event / Trigger | Guard | Action | To |
|---|---|---|---|---|
| `ORPHAN_DETECTED` | `reclaim_orphaned_plugin_data_dirs()` | `TOKEN_OPTIMIZER_RECLAIM_ORPHANED_DATA=1` + re-checked unregistered + symlink-free + age >= max(7, days) | `os.rename(path, quarantine)` | `QUARANTINED` |
| `QUARANTINED` | Revalidation fails (re-registered or touched) | Post-rename check fails | `os.rename(quarantine, path)` (rollback) | `REGISTERED_ACTIVE` / `ORPHAN_DETECTED` |
| `QUARANTINED` | Revalidation passes | Still unregistered, aged, symlink-free | `shutil.rmtree(quarantine)` + append `orphan-reclamation.log` | `RECLAIMED` |
| `CANONICAL_NOOP` | Dev symlink newer than cache | `_backup_dir_writable` + `_is_confined_to_cache` | Backup tree first, then `shutil.rmtree(stale_skill)` | `RECONCILED` |
| `CANONICAL_NOOP` | Backup dir unwritable | `not _backup_dir_writable` | Emit abort warning, touch nothing | `ABORTED` |
| `REGISTERED_ACTIVE` | `reconcile_uninstall(remove=True)` | `installPath` missing and `not daemon_alive` | Backup manifest, atomically prune stale entry | Manifest cleaned |

## State Diagram

```mermaid
stateDiagram-v2
    [*] --> REGISTERED_ACTIVE
    REGISTERED_ACTIVE --> ORPHAN_DETECTED: "unregistered + age >= 7d"
    ORPHAN_DETECTED --> QUARANTINED: "opt-in=1 -> os.rename"
    QUARANTINED --> REGISTERED_ACTIVE: "re-registered in gap -> rename back"
    QUARANTINED --> RECLAIMED: "revalidated -> rmtree + audit log"
    REGISTERED_ACTIVE --> LEGACY_BACKUP: "all plugin data dirs absent"
    LEGACY_BACKUP --> [*]: "backup directory resolver returns legacy path"
    RECLAIMED --> [*]: "reclamation of this directory completes"
```

## Invariants
- **I-IP1 (Strict subdir confinement)**: `_is_safe_subdir` rejects the shared `plugins/data` root itself, any symlink, and any path escaping `plugins/data`.
- **I-IP2 (Foreign `CLAUDE_PLUGIN_DATA` rejection)**: `resolve_claude_plugin_data_env()` accepts `CLAUDE_PLUGIN_DATA` ONLY if it is registered in `installed_plugins.json` for `token-optimizer@*`.
- **I-IP3 (Backup-before-delete)**: `install_reconcile` never removes a stale cache skill tree without first copying it to a writable backup dir and verifying confinement (`_is_confined_to_cache`).
- **I-IP4 (Live-daemon uninstall protection)**: `reconcile_uninstall` never marks our `installed_plugins.json` key stale while a verified `token-optimizer-daemon` responds on the daemon port (unless `daemon_already_stopped=True`).
- **I-IP5 (Opt-in orphan reclamation)**: Orphaned plugin data dirs are NEVER deleted unless `TOKEN_OPTIMIZER_RECLAIM_ORPHANED_DATA=1` and minimum age `>= 7` days.
- **I-IP6 (Locator safety)**: Cursor's `_locate_measure_py` refuses symlinks and requires filename `measure.py`.
- **I-IP7 (Safe ancestor-cache temp naming)**: `_store_ancestor_negative` serializes concurrent threads with a lock and writes via `O_CREAT|O_EXCL` with a per-write `os.urandom(8).hex()` nonce. (**Fixed in D11.**)

## Crash Behavior at Each Write Step
1. **Crash after `os.rename(path, quarantine)` and before `rmtree`**: Original pathname is free for any fresh install; `.reclaiming-*` sits harmlessly outside the `token-optimizer-*` glob (manual cleanup or later sweep).
2. **Crash after backup in `install_reconcile`, before `rmtree`**: Backup persists under `_backups/token-optimizer/<ts>/`; next `ensure-health` retries reconcile idempotently.
3. **Crash during `reconcile_uninstall` `_atomic_write_json`**: Temp `.tmp-*.json` unlinked in `finally`; backup copy already saved.
4. **Crash during `_store_ancestor_negative`**: Uses `O_CREAT|O_EXCL` temp file `.ancestor-scan-v2.json.<pid>.<16hex>.tmp` serialized under a thread lock with `except` cleanup (**Fixed in D11**).

## Concurrency Behavior
- **Concurrent reinstall during orphan reclamation**: Atomic rename to `quarantine` + post-rename revalidation guarantees a concurrent reinstall creating a new directory at `path` is never deleted.
- **Concurrent threads updating `ancestor-scan-v2.json`**: Serialized by `_ANCESTOR_WRITE_LOCK` and unique `O_CREAT|O_EXCL` nonce temp filenames (**Fixed in D11**).

## Lifecycle Events
- **`/clear` & compaction**: Untouched.
- **`SessionEnd`**: Flush worker runs `reclaim_orphaned_plugin_data_dirs()` (detect-only unless opted in).
- **`uninstall`**: `measure.py cleanup --confirm` runs `reconcile_uninstall(remove=True, daemon_already_stopped=True)`. Bridge uninstallers remove `measure-path` and payload dirs.

## Recovery
If a quarantine `.reclaiming-*` dir remains after a crash, remove it once verified unused. If `ancestor-scan-v2.json` is corrupt, `_load_ancestor_entries()` returns `{}` automatically (self-healing).

## Defects & Verification
- **D11 (FIXED)**: `runtime_env._store_ancestor_negative` now uses a thread lock and `O_CREAT|O_EXCL` temp files with a unique random nonce. Verified by passing regression test `test_defect_d11_ancestor_cache_concurrent_threads_temp_collision` in [test_state_machine_install_pointer.py](../../tests/test_state_machine_install_pointer.py).
