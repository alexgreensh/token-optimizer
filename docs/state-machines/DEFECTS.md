# Token Optimizer State-Machine Defects Register

Every entry below is a **confirmed invariant violation** on current runtime code,
ranked from highest to lowest **user harm**. Each defect is backed by one or more
reproducing tests marked `@pytest.mark.xfail(strict=True)` so that any future fix
immediately flips the test to `XPASS` (failing CI until the `xfail` marker is
removed and promoted to a permanent passing regression guard).

No runtime code was modified by this mapping pass.

## Summary Table (17 Defects, 19 Strict-XFail Tests)

| Rank | ID | Severity | State Machine(s) | Summary | Strict-XFail Test(s) |
|---|---|---|---|---|---|
| 1 | **D1** | P0 (Permanent Liveness Wedge) | `session-end-flush` | Truncated/corrupt `.session-end-flush.lock/owner` permanently deadlocks flush lock forever (ignores `max_age_seconds`) | `tests/test_state_machine_session_end_flush.py::test_defect_d1_truncated_owner_permanently_deadlocks_flush_lock` |
| 2 | **D5** | P0 (User Config Clobber / Crash) | `config-cache`, `consent-gate` | `_write_config_flag` treats corrupt JSON as `{}` (wiping user flags/consent) and raises unhandled `UnicodeDecodeError` on invalid UTF-8 | `tests/test_state_machine_config_cache.py::test_defect_d5_write_config_flag_corrupt_clobber_and_invalid_utf8` |
| 3 | **D7** | P1 (Spawn Storm / Fail-Open Gate) | `session-end-flush` | `dashboard_heal_claim.claim` returns `True` on `OSError` (unwritable `SNAPSHOT_DIR`), spawning a detached self-heal worker on every hook | `tests/test_state_machine_session_end_flush.py::test_defect_d7_dashboard_heal_claim_fails_open_on_unwritable_dir` |
| 4 | **D8** | P1 (Hook Crash on Corrupt Sidecar) | `cold-guard` | `cold_guard._maybe_marker` catches only `FileNotFoundError`, raising unhandled `JSONDecodeError` out of `evaluate()` on corrupt marker | `tests/test_state_machine_cold_guard.py::test_defect_d8_corrupt_marker_breaks_evaluate_instead_of_failing_open` |
| 5 | **D2** | P1 (Duplicate/Repeating User Nudges) | `bridge-antigravity` | `handle_pre_invocation` checks `_nudge_already_sent` outside `flock` and `_record_nudge` swallows `os.replace` `OSError` | `tests/test_state_machine_bridge_antigravity.py::test_defect_d2_pre_invocation_duplicate_nudge_race_and_swallowed_replace_error` |
| 6 | **D3** | P1 (Duplicate Background Processes) | `bridge-antigravity` | `handle_stop` checks `_rollup_lease_held` and writes `_touch_rollup_lease` without a lock, spawning duplicate rollup + dashboard pairs | `tests/test_state_machine_bridge_antigravity.py::test_defect_d3_concurrent_stop_duplicate_rollup_spawn` |
| 7 | **D10** | P1 (Generation Rollback / ABA) | `context-reset`, `read-cache` | `bump_reset_epoch` uses `CAST(CAST(value AS INTEGER) + 1 AS TEXT)`, rolling corrupt `reset_epoch` back to `'1'` and colliding with stale epoch-1 writers | `tests/test_state_machine_context_reset.py::test_defect_d10_corrupt_epoch_heal_aba_rollback` |
| 8 | **D16** | P1 (5-Min Liveness Stall) | `codemap-index` | `codemap_hint.warm_index` writes `.building` before `spawn_detached` and never unlinks it on spawn failure, blocking index warm-up for 300 s | `tests/test_state_machine_codemap_index.py::test_defect_d16_failed_spawn_leaks_building_lock` |
| 9 | **D15** | P2 (Duplicate Indexer Spawn) | `codemap-index` | `codemap_hint.warm_index` uses non-atomic `lock.exists()` + `lock.write_text()`, allowing concurrent `SessionStart`/`SubagentStart` hooks to spawn duplicate indexers | `tests/test_state_machine_codemap_index.py::test_defect_d15_warm_index_concurrent_duplicate_spawn` |
| 10 | **D4** | P2 (Stale Config Cache Read) | `config-cache` | `config_cache.read` keys only on `(path, mtime_ns, size)` without `st_ino`, serving stale flags after same-size same-mtime atomic replace | `tests/test_state_machine_config_cache.py::test_defect_d4_stale_read_on_same_size_same_mtime_atomic_replace` |
| 11 | **D6** | P2 (Concurrent Temp-File Clobber) | `checkpoint`, `trends-cursors` | Fixed shared `.tmp` paths (`resumable-<sid>.json.tmp` and `codemap/pending.tmp`) collide under concurrent writers without `mkstemp` or lock | `tests/test_state_machine_checkpoint.py::test_defect_d6_resumable_flag_uses_fixed_shared_temp_file`, `tests/test_state_machine_trends_cursors.py::test_defect_d6_codemap_write_pending_fixed_temp_collision` |
| 12 | **D9** | P2 (Stale Lock Takeover Race) | `cold-compile-gate` | `_take_compile_lock` unlinks stale lock by pathname without inode verification, letting a second racer delete the first winner's fresh lock | `tests/test_state_machine_cold_compile_gate.py::test_defect_d9_concurrent_stale_lock_takeover_single_winner` |
| 13 | **D13** | P2 (Lost Streak Increments) | `thrash-guard` | `thrash_guard.check` catches `BEGIN IMMEDIATE` errors and falls through to an unlocked read-modify-write, losing concurrent streak increments | `tests/test_state_machine_thrash_guard.py::test_defect_d13_unlocked_rmw_when_begin_immediate_fails` |
| 14 | **D17** | P2 (Lost User Action Declines) | `next-actions` | `next_actions.main` (`decline`/`restore`) performs unlocked read-modify-write on `next_declined.json`, losing concurrent declines | `tests/test_state_machine_next_actions.py::test_defect_d17_concurrent_declines_lose_update` |
| 15 | **D11** | P2 (Concurrent Thread Temp Collision) | `install-pointer` | `runtime_env._store_ancestor_negative` uses a per-PID temp filename without thread nonce or lock, causing concurrent threads to collide and drop entries | `tests/test_state_machine_install_pointer.py::test_defect_d11_ancestor_cache_concurrent_threads_temp_collision` |
| 16 | **D12** | P3 (Unbounded Lock Artifact Leak) | `bridge-cursor`, `bridge-other-hosts`, `lease-lock` | `cursor_bridge_rollup._sweep_stale_locks` and `grok_hook_bridge._sweep_stale_locks` glob only `*.lock` and `.*.lock.candidate-*`, leaking aged `.*.lock.reclaim-*` forever | `tests/test_state_machine_bridge_cursor.py::test_defect_d12_sweep_stale_locks_misses_reclaim_artifacts`, `tests/test_state_machine_bridge_other_hosts.py::test_defect_d12_grok_sweep_stale_locks_misses_reclaim_artifacts` |
| 17 | **D14** | P3 (Power-Loss Durability Gap) | `settings-write`, `config-cache`, `consent-gate`, `checkpoint`, `tool-archive`, `keepwarm`, `next-actions`, `bridge-codex`, `bridge-cursor`, `bridge-other-hosts` | Atomic JSON/TOML writers perform temp-write + `os.replace` without `os.fsync` on the temp file or parent directory | `tests/test_state_machine_settings_write.py::test_defect_d14_settings_atomic_write_omits_fsync` |

---

## Detailed Defect Specifications

### D1 (Rank 1, P0): Truncated `.session-end-flush.lock/owner` Permanently Deadlocks Flush Lock
- **Machine**: [session-end-flush.md](session-end-flush.md)
- **Owner**: `skills/token-optimizer/scripts/_measure/session_flush_lock.py`
- **Invariant violated**: **I-SEF1 (Liveness)** — a crashed holder must never permanently block future `SessionEnd` flushes past `max_age_seconds`.
- **Root cause & user harm**: When a crash occurs after `mkdir(".session-end-flush.lock")` and while writing `owner` (leaving a 0-byte or truncated JSON file), `acquire()` cannot parse `owner`, refuses to reclaim the lock even when its mtime is hours/days past `max_age_seconds`, and returns `False` forever. All future `SessionEnd` flushes, trends updates, and dashboard refreshes silently stall until manual deletion.
- **Reproduction**: `tests/test_state_machine_session_end_flush.py::test_defect_d1_truncated_owner_permanently_deadlocks_flush_lock`
- **Fix direction**: Fall back to directory/owner `st_mtime` against `max_age_seconds` when `owner` is missing or unparseable, and reclaim via rename-then-remove under the guard.
- **Escape analysis**: Crash-injection test creating a 0-byte/truncated `owner` file with backdated mtime and asserting `acquire()` reclaims it.

### D5 (Rank 2, P0): `_write_config_flag` Clobbers Corrupt `config.json` and Crashes on Invalid UTF-8
- **Machine**: [config-cache.md](config-cache.md), [consent-gate.md](consent-gate.md)
- **Owner**: `skills/token-optimizer/scripts/_measure/lifecycle.py` (`_write_config_flag`)
- **Invariant violated**: **I-CC2 (No silent config clobber / fail-closed on corruption)** — a corrupt `config.json` must never be overwritten with `{flag: val}` (destroying `consent`, `keepwarm_opted_in`, and user toggles), and invalid UTF-8 bytes must not raise an unhandled exception.
- **Root cause & user harm**: `_write_config_flag` catches `json.JSONDecodeError` and falls back to `{}`, then overwrites `config.json` with only the single flag being updated. Worse, `read_text(encoding="utf-8")` does not catch `UnicodeDecodeError`, crashing the caller on non-UTF-8 bytes.
- **Reproduction**: `tests/test_state_machine_config_cache.py::test_defect_d5_write_config_flag_corrupt_clobber_and_invalid_utf8`
- **Fix direction**: Quarantine/refuse to overwrite corrupt or non-UTF-8 `config.json` (like `settings.json` guard does) and return `False` without clobbering user preferences.
- **Escape analysis**: Fuzz/corrupt-file test passing truncated JSON and `b"\xff\xfe"` to `_write_config_flag`.

### D7 (Rank 3, P1): `dashboard_heal_claim.claim` Fails Open on Unwritable Directory
- **Machine**: [session-end-flush.md](session-end-flush.md)
- **Owner**: `skills/token-optimizer/scripts/_measure/dashboard_heal_claim.py`
- **Invariant violated**: **I-SEF3 (Fail-closed spawn throttle)** — an unwritable or full `SNAPSHOT_DIR` must suppress detached self-heal spawns rather than spawning on every hook.
- **Root cause & user harm**: When creating/statting `dashboard.heal.lock` raises `OSError` (disk full, read-only mount, permissions), `claim()` returns `True`, triggering a detached `measure.py dashboard` spawn on every hook event (process storm under exactly the degraded condition the lock exists to contain).
- **Reproduction**: `tests/test_state_machine_session_end_flush.py::test_defect_d7_dashboard_heal_claim_fails_open_on_unwritable_dir`
- **Fix direction**: Return `False` on `OSError` (matching the Antigravity and Cursor rollup throttle fail-closed contract).
- **Escape analysis**: Unit test pointing `dashboard_heal_claim.claim` at a read-only/blocked path and asserting `False`.

### D8 (Rank 4, P1): Corrupt `cold-guard` Marker Crashes `evaluate()` Instead of Failing Open
- **Machine**: [cold-guard.md](cold-guard.md)
- **Owner**: `skills/token-optimizer/scripts/_measure/cold_guard.py` (`_maybe_marker`)
- **Invariant violated**: **I-CLG4 (Fail-open on corrupt per-session marker)** — a truncated or corrupt `<sha256(sid)>.json` marker must never crash `UserPromptSubmit` evaluation.
- **Root cause & user harm**: `_maybe_marker` catches only `FileNotFoundError`, so a corrupt marker file lets `json.JSONDecodeError` (or `UnicodeDecodeError`) propagate out of `evaluate()`, breaking cold-guard processing for that session until the file is deleted.
- **Reproduction**: `tests/test_state_machine_cold_guard.py::test_defect_d8_corrupt_marker_breaks_evaluate_instead_of_failing_open`
- **Fix direction**: Catch `(OSError, ValueError, UnicodeError)` in `_maybe_marker` and treat a corrupt marker as absent (or unlink and recompute).
- **Escape analysis**: Corrupt-JSON test on `<sha256(sid)>.json` before calling `cold_guard.evaluate()`.

### D2 (Rank 5, P1): Antigravity `handle_pre_invocation` Nudge Check-Then-Write Race & Swallowed Replace Error
- **Machine**: [bridge-antigravity.md](bridge-antigravity.md)
- **Owner**: `skills/token-optimizer/scripts/antigravity_hook_bridge.py` (`handle_pre_invocation`, `_nudge_already_sent`, `_record_nudge`)
- **Invariant violated**: **I-BA2 (At-most-once nudge per threshold)** — concurrent `pre-invocation` hooks must emit at most one 70% / 85% nudge, and a failed persistence write must not emit a repeating nudge.
- **Root cause & user harm**: `_nudge_already_sent` runs outside any lock, then `_record_nudge` acquires `flock` only for the write and swallows `os.replace` `OSError`. Two concurrent invocations both see `False` and double-inject system messages; a read-only nudge dir causes the nudge to repeat on every single prompt.
- **Reproduction**: `tests/test_state_machine_bridge_antigravity.py::test_defect_d2_pre_invocation_duplicate_nudge_race_and_swallowed_replace_error`
- **Fix direction**: Hold `flock` across check-and-record in a single atomic `_claim_nudge(home, cid, threshold) -> bool` helper and fail closed (`return False`) when persistence fails.
- **Escape analysis**: Barrier-synchronized two-thread test + read-only target test for `handle_pre_invocation`.

### D3 (Rank 6, P1): Antigravity `handle_stop` Concurrent Duplicate Rollup + Dashboard Spawns
- **Machine**: [bridge-antigravity.md](bridge-antigravity.md)
- **Owner**: `skills/token-optimizer/scripts/antigravity_hook_bridge.py` (`handle_stop`)
- **Invariant violated**: **I-BA3 (Single rollup+dashboard pair per throttle window)** — two concurrent `stop` hooks must spawn at most 1 pair (2 detached processes, not 4).
- **Root cause & user harm**: `_rollup_lease_held(home)` and `_touch_rollup_lease(home)` have no lock between check and write. Concurrent stops both observe lease unheld and both spawn `antigravity-rollup` + `dashboard`.
- **Reproduction**: `tests/test_state_machine_bridge_antigravity.py::test_defect_d3_concurrent_stop_duplicate_rollup_spawn`
- **Fix direction**: Wrap `_rollup_lease_held` + `_touch_rollup_lease` inside an exclusive lock (matching Cursor's `.stop-rollup.lock`).
- **Escape analysis**: Barrier-synchronized two-thread test around `_rollup_lease_held` asserting `len(spawns) == 2`.

### D10 (Rank 7, P1): `bump_reset_epoch` Corrupt-Value Heal Causes ABA Generation Rollback
- **Machine**: [context-reset.md](context-reset.md), [read-cache.md](read-cache.md)
- **Owner**: `skills/token-optimizer/scripts/reset_epoch.py` (`bump_reset_epoch`)
- **Invariant violated**: **I-CR1 (Monotonic generation number)** — `reset_epoch` must never roll backwards or reuse a previously issued generation.
- **Root cause & user harm**: `bump_reset_epoch` computes `CAST(CAST(value AS INTEGER) + 1 AS TEXT)` in SQLite. If `session_meta.reset_epoch` is corrupted to non-numeric text (e.g., `"corrupt"`), SQLite casts it to `0` and bumps it to `"1"`. A stale writer from pre-reset epoch `"1"` now matches `expected_reset_epoch == "1"` (ABA collision) and can resurrect stale `file_reads` rows after `/clear` or compaction.
- **Reproduction**: `tests/test_state_machine_context_reset.py::test_defect_d10_corrupt_epoch_heal_aba_rollback`
- **Fix direction**: Detect non-integer `reset_epoch` and heal to a strictly higher monotonic floor (e.g., `max(int_value + 1, int(time.time_ns()))` or a random/UUID-suffixed epoch token) so a healed epoch can never collide with prior small integers.
- **Escape analysis**: Corruption test injecting a non-numeric `reset_epoch` after epoch >= 1 and verifying the healed epoch rejects a stale epoch-1 writer.

### D16 (Rank 8, P1): `codemap_hint.warm_index` Leaks `.building` Lock on Spawn Failure (300 s Liveness Stall)
- **Machine**: [codemap-index.md](codemap-index.md)
- **Owner**: `skills/token-optimizer/scripts/codemap_hint.py` (`warm_index`)
- **Invariant violated**: **I-CM2 (Liveness on spawn failure)** — if `spawn_detached` fails (`None` or raises), `.building` must be unlinked immediately.
- **Root cause & user harm**: `warm_index()` writes `<hash>.building` before invoking `spawn_detached(...)` and never cleans it up when `spawn_detached` returns `None` or raises. Subsequent `SessionStart`/`SubagentStart` hooks see a fresh `.building` file and skip index builds for `LOCK_FRESH_S = 300` seconds.
- **Reproduction**: `tests/test_state_machine_codemap_index.py::test_defect_d16_failed_spawn_leaks_building_lock`
- **Fix direction**: Unlink `lock` in `if proc is None:` and `except Exception:` (matching `module_runner._start_background_compile`).
- **Escape analysis**: Mock `spawn_detached` returning `None` and assert `not lock.exists()`.

### D15 (Rank 9, P2): `codemap_hint.warm_index` Non-Atomic Lock Check-Then-Write Permits Duplicate Indexers
- **Machine**: [codemap-index.md](codemap-index.md)
- **Owner**: `skills/token-optimizer/scripts/codemap_hint.py` (`warm_index`)
- **Invariant violated**: **I-CM1 (Single background indexer per project)** — concurrent `SessionStart`/`SubagentStart` hooks must spawn at most one `codemap.py refresh` worker per project.
- **Root cause & user harm**: `if lock.exists() and ...: return False` followed by `lock.write_text(str(os.getpid()))` has no atomic create (`O_CREAT|O_EXCL`) or `flock`. Concurrent hooks both observe absent/stale `.building`, overwrite it, and spawn competing SQLite index builders on the same `<hash>.db`.
- **Reproduction**: `tests/test_state_machine_codemap_index.py::test_defect_d15_warm_index_concurrent_duplicate_spawn`
- **Fix direction**: Claim `.building` via `LeaseLock` or `O_CREAT|O_EXCL` (with inode-verified stale reclaim).
- **Escape analysis**: Barrier-synchronized two-thread test around `Path.exists` asserting `len(spawns) == 1`.

### D4 (Rank 10, P2): `config_cache.read` Stale Hit on Same-Size Same-Mtime Atomic Replace
- **Machine**: [config-cache.md](config-cache.md)
- **Owner**: `skills/token-optimizer/scripts/_measure/config_cache.py` (`read`)
- **Invariant violated**: **I-CC1 (Linearizable read after completed atomic replace)** — a reader starting after a completed `os.replace` must see the new config, even if `st_size` and `st_mtime_ns` match (coarse filesystem timestamps or equal-length JSON toggles like `true` vs `false` padded / `"a"` vs `"b"`).
- **Root cause & user harm**: Cache key is `(path, st_mtime_ns, st_size)` without `st_ino` (and `st_dev`). Because atomic replace creates a new inode, an equal-size update within the same filesystem timestamp tick returns stale cached config in long-lived daemon/server processes.
- **Reproduction**: `tests/test_state_machine_config_cache.py::test_defect_d4_stale_read_on_same_size_same_mtime_atomic_replace`
- **Fix direction**: Include `(st.st_dev, st.st_ino)` in the cache key.
- **Escape analysis**: Test replacing `config.json` with an equal-length payload and backdating mtime to match the prior file, asserting `config_cache.read` returns the new value.

### D6 (Rank 11, P2): Fixed Shared Temp Filenames Collide Under Concurrent Writers
- **Machine**: [checkpoint.md](checkpoint.md), [trends-cursors.md](trends-cursors.md)
- **Owner**: `skills/token-optimizer/scripts/_measure/continuity.py` (`_write_resumable_flag`), `skills/token-optimizer/scripts/codemap_ledger.py` (`_write_pending`)
- **Invariant violated**: **I-CP3 / I-TC4 (No concurrent temp-file collision)** — two concurrent atomic writers must never share a deterministic `.tmp` pathname.
- **Root cause & user harm**: `_write_resumable_flag` writes to `p.with_suffix(".json.tmp")` and `_write_pending` writes to `pending.tmp` without a lock or unique suffix. Concurrent writers overwrite each other's in-flight temp file or fail with `FileNotFoundError` on `os.replace`.
- **Reproduction**:
  - `tests/test_state_machine_checkpoint.py::test_defect_d6_resumable_flag_uses_fixed_shared_temp_file`
  - `tests/test_state_machine_trends_cursors.py::test_defect_d6_codemap_write_pending_fixed_temp_collision`
- **Fix direction**: Stage via `tempfile.mkstemp(dir=target.parent, prefix=...)` before `os.replace`.
- **Escape analysis**: Static grep check rejecting fixed `.tmp` paths passed to `os.replace`, plus concurrent two-thread write test.

### D9 (Rank 12, P2): `module_runner._take_compile_lock` Blind Pathname Unlink on Stale Reclaim
- **Machine**: [cold-compile-gate.md](cold-compile-gate.md)
- **Owner**: `hooks/module_runner.py` (`_take_compile_lock`)
- **Invariant violated**: **I-CCG3 (Single winner on stale lock takeover)** — two contenders reclaiming the same stale `.token-optimizer-compile.lock` must produce at most one winner.
- **Root cause & user harm**: After checking stale mtime, `_take_compile_lock` calls `os.unlink(lock_path)` by pathname without verifying the inode still matches the stale lock. Racer B can unlink Racer A's freshly created lock and then create its own, leaving two concurrent background bytecode compilers racing on the same `.pyc` directory.
- **Reproduction**: `tests/test_state_machine_cold_compile_gate.py::test_defect_d9_concurrent_stale_lock_takeover_single_winner`
- **Fix direction**: Use `LeaseLock`-style atomic rename-with-hash or verify `(st_dev, st_ino)` / use `flock` on a permanent lock file.
- **Escape analysis**: Interleaving test injecting a fresh takeover right before `os.unlink(lock)`.

### D13 (Rank 13, P2): `thrash_guard.check` Falls Through to Unlocked RMW When `BEGIN IMMEDIATE` Fails
- **Machine**: [thrash-guard.md](thrash-guard.md)
- **Owner**: `skills/token-optimizer/scripts/thrash_guard.py` (`check`)
- **Invariant violated**: **I-TG2 (Serialized streak updates)** — concurrent Bash hook completions must not lose `command_run_streaks` increments.
- **Root cause & user harm**: `thrash_guard.check` wraps `BEGIN IMMEDIATE` in `try/except sqlite3.OperationalError: pass` and continues reading and upserting outside a write transaction. Under DB lock contention, two concurrent hooks both read count `N`, both write `N+1`, and a thrash loop takes extra iterations to detect (or misses the alert threshold).
- **Reproduction**: `tests/test_state_machine_thrash_guard.py::test_defect_d13_unlocked_rmw_when_begin_immediate_fails`
- **Fix direction**: Either fail open (skip update cleanly) or execute an atomic SQL `INSERT ... ON CONFLICT DO UPDATE SET run_count = CASE ...` statement.
- **Escape analysis**: Test injecting `OperationalError("database is locked")` on `BEGIN IMMEDIATE` and checking concurrent increment preservation.

### D17 (Rank 14, P2): `next_actions` Unlocked Read-Modify-Write on `next_declined.json`
- **Machine**: [next-actions.md](next-actions.md)
- **Owner**: `skills/token-optimizer/scripts/_measure/next_actions.py` (`main` decline/restore; same pattern on `next_action_history.json` in `on_savings_refresh`)
- **Invariant violated**: **I-NA3 (No lost decline/restore updates)** — concurrent `decline`/`restore` calls must preserve every user preference update.
- **Root cause & user harm**: `main()` reads `next_declined.json`, mutates the dict in memory, and calls `_write()` with no lock. Two concurrent `decline` commands lose one of the declined action IDs.
- **Reproduction**: `tests/test_state_machine_next_actions.py::test_defect_d17_concurrent_declines_lose_update`
- **Fix direction**: Guard `next_declined.json` (and `next_action_history.json`) mutations with `_exclusive()` on a sidecar lock file (already imported in `next_actions.py`).
- **Escape analysis**: Barrier-synchronized two-thread test declining two distinct IDs and asserting both survive.

### D11 (Rank 15, P2): `runtime_env._store_ancestor_negative` Per-PID Temp File Collides Across Threads
- **Machine**: [install-pointer.md](install-pointer.md)
- **Owner**: `skills/token-optimizer/scripts/runtime_env.py` (`_store_ancestor_negative`)
- **Invariant violated**: **I-IP5 (Thread-safe negative ancestor cache updates)** — concurrent threads in the same process updating `ancestor-scan-v2.json` must not collide on temp files or drop cached entries.
- **Root cause & user harm**: `_store_ancestor_negative` names its temp file using only `os.getpid()` (no thread ID, nonce, or `mkstemp`), and performs an unlocked RMW. In multi-threaded runners/daemons, two threads collide on the exact same temp path and drop entries or raise `FileNotFoundError`.
- **Reproduction**: `tests/test_state_machine_install_pointer.py::test_defect_d11_ancestor_cache_concurrent_threads_temp_collision`
- **Fix direction**: Use `tempfile.mkstemp(dir=cache.parent)` and serialize RMW with a lock.
- **Escape analysis**: Multi-threaded barrier test writing distinct keys concurrently to `_store_ancestor_negative`.

### D12 (Rank 16, P3): Cursor & Grok `_sweep_stale_locks` Leak Aged `.reclaim-*` Artifacts Forever
- **Machine**: [bridge-cursor.md](bridge-cursor.md), [bridge-other-hosts.md](bridge-other-hosts.md), [lease-lock.md](lease-lock.md)
- **Owner**: `skills/token-optimizer/scripts/cursor_bridge_rollup.py` (`_sweep_stale_locks`), `skills/token-optimizer/scripts/grok_hook_bridge.py` (`_sweep_stale_locks`)
- **Invariant violated**: **I-BC6 / I-BO4 (Bounded lock-directory growth)** — stale-lock sweepers must clean all `LeaseLock` crash artifacts (`*.lock`, `.*.lock.candidate-*`, `.*.lock.reclaim-*`, `.*.lock.stale-*`).
- **Root cause & user harm**: Both sweepers only glob `*.lock` and `.*.lock.candidate-*`. Any crash during `LeaseLock` stale-reclaim leaves `.*.lock.reclaim-<sha256>` (and `.stale-*`) files in `.locks/` that are never cleaned, slowly accumulating inodes over months of heavy usage.
- **Reproduction**:
  - `tests/test_state_machine_bridge_cursor.py::test_defect_d12_sweep_stale_locks_misses_reclaim_artifacts`
  - `tests/test_state_machine_bridge_other_hosts.py::test_defect_d12_grok_sweep_stale_locks_misses_reclaim_artifacts`
- **Fix direction**: Reuse `_measure/lease_candidate_cleanup.py` (or add `.*.lock.reclaim-*` and `.*.lock.stale-*` globs) in both sweepers.
- **Escape analysis**: Sweeper unit test seeding every `LeaseLock` temp-file pattern with backdated mtime and asserting all are removed.

### D14 (Rank 17, P3): Atomic JSON/TOML Writers Omit `os.fsync` on Temp File and Parent Directory
- **Machine**: [settings-write.md](settings-write.md), [config-cache.md](config-cache.md), [consent-gate.md](consent-gate.md), [checkpoint.md](checkpoint.md), [tool-archive.md](tool-archive.md), [keepwarm.md](keepwarm.md), [next-actions.md](next-actions.md), [bridge-codex.md](bridge-codex.md), [bridge-cursor.md](bridge-cursor.md), [bridge-other-hosts.md](bridge-other-hosts.md)
- **Owner**: `_measure/lifecycle.py` (`_write_settings_atomic_locked`, `_write_config_flag`), `hooks/run.py` (legacy consent backfill), `codex_io.py` (`atomic_write`), `_measure/continuity.py` (`_write_checkpoint_atomic`), `_measure/cache_policy.py` (`_write_keepwarm_tripwire_sidecar`), `_measure/next_actions.py` (`_write`), `archive_result.py` (`_atomic_write_json`), `cursor_read_cache.py`, `grok_hook_bridge.py`.
- **Invariant violated**: **Crash consistency (temp -> fsync file -> rename -> fsync dir)** — on sudden power loss or kernel panic, an `os.replace` without prior `os.fsync` on the temp file can leave a 0-byte or stale file on non-ordered filesystems, and without parent-dir `os.fsync` the rename itself can disappear after reboot.
- **Root cause & user harm**: While `LeaseLock` itself calls `os.fsync`, the JSON/TOML payload writers close the temp file and immediately call `os.replace()` with zero `os.fsync` calls. On normal process kills (`SIGKILL`), POSIX page cache still makes `os.replace` atomic; the failure mode triggers on sudden power loss / OS crash.
- **Reproduction**: `tests/test_state_machine_settings_write.py::test_defect_d14_settings_atomic_write_omits_fsync`
- **Fix direction**: Introduce a shared `atomic_write_bytes(path, data, *, durable=True)` helper that performs `write -> flush -> os.fsync(fd) -> close -> os.replace -> fsync_dir(parent)` for critical user files (`settings.json`, `config.json`, `config.toml`, tripwires, checkpoints).
- **Escape analysis**: `os.fsync` spy test on critical-state atomic writers verifying both file-FD and directory-FD fsync around `os.replace`.
