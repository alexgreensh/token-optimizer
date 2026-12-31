# Token Optimizer State-Machine Defects Register

Every entry below was a **confirmed invariant violation** on baseline commit `21f1cbee`,
ranked from highest to lowest **user harm**. The first 17 defects (19 regression tests, plus
non-vacuous concurrency/durability assertions) have now been fixed on branch
`docs/state-machines`, with every `@pytest.mark.xfail(strict=True)` marker removed so
each test acts as a permanent passing regression guard.

## Summary Table (17 Defects Fixed, 19 Promoted Regression Tests)

| Rank | ID | Status | Severity | State Machine(s) | Fixed In | Regression Test(s) |
|---|---|---|---|---|---|---|
| 1 | **D1** | **FIXED** | P0 (Permanent Liveness Wedge) | `session-end-flush` | `skills/token-optimizer/scripts/_measure/session_flush_lock.py` (`acquire`) | `tests/test_state_machine_session_end_flush.py::test_defect_d1_truncated_owner_permanently_deadlocks_flush_lock` |
| 2 | **D5** | **FIXED** | P0 (User Config Clobber) | `config-cache`, `consent-gate` | `skills/token-optimizer/scripts/_measure/lifecycle.py` (`_write_config_flag`) | `tests/test_state_machine_config_cache.py::test_defect_d5_write_config_flag_corrupt_clobber_and_invalid_utf8` |
| 3 | **D7** | **FIXED** | P1 (Spawn Storm / Fail-Open Gate) | `session-end-flush` | `skills/token-optimizer/scripts/_measure/dashboard_heal_claim.py` (`claim`), `skills/token-optimizer/scripts/_measure/selfheal_guard.py` (`_write_backoff`) | `tests/test_state_machine_session_end_flush.py::test_defect_d7_dashboard_heal_claim_fails_open_on_unwritable_dir`, `tests/test_dashboard_version_selfheal.py::test_heal_spawn_due_fails_closed` |
| 4 | **D8** | **FIXED** | P1 (Hook Crash on Corrupt Sidecar) | `cold-guard` | `skills/token-optimizer/scripts/_measure/cold_guard.py` (`_maybe_marker`) | `tests/test_state_machine_cold_guard.py::test_defect_d8_corrupt_marker_breaks_evaluate_instead_of_failing_open` |
| 5 | **D2** | **FIXED** | P1 (Duplicate/Repeating User Nudges) | `bridge-antigravity` | `skills/token-optimizer/scripts/antigravity_hook_bridge.py` (`_claim_nudge`, `_record_nudge`, `handle_pre_invocation`, `_fallback_restore`) | `tests/test_state_machine_bridge_antigravity.py::test_defect_d2_pre_invocation_duplicate_nudge_race_and_swallowed_replace_error` |
| 6 | **D3** | **FIXED** | P1 (Duplicate Background Processes) | `bridge-antigravity` | `skills/token-optimizer/scripts/antigravity_hook_bridge.py` (`_claim_rollup_lease`, `handle_stop`) | `tests/test_state_machine_bridge_antigravity.py::test_defect_d3_concurrent_stop_duplicate_rollup_spawn` |
| 7 | **D10** | **FIXED** | P1 (Generation Rollback / ABA) | `context-reset`, `read-cache` | `skills/token-optimizer/scripts/reset_epoch.py` (`bump_reset_epoch`) | `tests/test_state_machine_context_reset.py::test_defect_d10_corrupt_epoch_heal_aba_rollback` |
| 8 | **D16** | **FIXED** | P1 (5-Min Liveness Stall) | `codemap-index` | `skills/token-optimizer/scripts/codemap_hint.py` (`warm_index`) | `tests/test_state_machine_codemap_index.py::test_defect_d16_failed_spawn_leaks_building_lock` |
| 9 | **D15** | **FIXED** | P2 (Duplicate Indexer Spawn) | `codemap-index` | `skills/token-optimizer/scripts/codemap_hint.py` (`_claim_building_lock`, `warm_index`) | `tests/test_state_machine_codemap_index.py::test_defect_d15_warm_index_concurrent_duplicate_spawn` |
| 10 | **D4** | **FIXED** | P2 (Stale Config Cache Read) | `config-cache` | `skills/token-optimizer/scripts/_measure/config_cache.py` (`read`) | `tests/test_state_machine_config_cache.py::test_defect_d4_stale_read_on_same_size_same_mtime_atomic_replace` |
| 11 | **D6** | **FIXED** | P2 (Concurrent Temp-File Clobber) | `checkpoint`, `trends-cursors` | `skills/token-optimizer/scripts/_measure/continuity.py` (`_write_resumable_flag`), `skills/token-optimizer/scripts/codemap_ledger.py` (`_write_pending`) | `tests/test_state_machine_checkpoint.py::test_defect_d6_resumable_flag_uses_fixed_shared_temp_file`, `tests/test_state_machine_trends_cursors.py::test_defect_d6_codemap_write_pending_fixed_temp_collision` |
| 12 | **D9** | **FIXED** | P2 (Stale Lock Takeover Race) | `cold-compile-gate` | `hooks/module_runner.py` (`_take_compile_lock`) | `tests/test_state_machine_cold_compile_gate.py::test_defect_d9_concurrent_stale_lock_takeover_single_winner`, `tests/test_state_machine_cold_compile_gate.py::test_d9_rename_interleaving_restores_winner_fresh_lock` |
| 13 | **D13** | **FIXED** | P2 (Lost Streak Increments) | `thrash-guard` | `skills/token-optimizer/scripts/thrash_guard.py` (`_atomic_streak_upsert`, `check`) | `tests/test_state_machine_thrash_guard.py::test_defect_d13_unlocked_rmw_when_begin_immediate_fails` |
| 14 | **D17** | **FIXED** | P2 (Lost User Action Declines) | `next-actions` | `skills/token-optimizer/scripts/_measure/next_actions.py` (`main`, `on_savings_refresh`) | `tests/test_state_machine_next_actions.py::test_defect_d17_concurrent_declines_lose_update` |
| 15 | **D11** | **FIXED** | P2 (Concurrent Thread Temp Collision) | `install-pointer` | `skills/token-optimizer/scripts/runtime_env.py` (`_store_ancestor_negative`) | `tests/test_state_machine_install_pointer.py::test_defect_d11_ancestor_cache_concurrent_threads_temp_collision` |
| 16 | **D12** | **FIXED** | P3 (Unbounded Lock Artifact Leak) | `bridge-cursor`, `bridge-other-hosts`, `lease-lock` | `skills/token-optimizer/scripts/cursor_bridge_rollup.py` (`_sweep_stale_locks`), `skills/token-optimizer/scripts/grok_hook_bridge.py` (`_sweep_stale_locks`) | `tests/test_state_machine_bridge_cursor.py::test_defect_d12_sweep_stale_locks_misses_reclaim_artifacts`, `tests/test_state_machine_bridge_other_hosts.py::test_defect_d12_grok_sweep_stale_locks_misses_reclaim_artifacts` |
| 17 | **D14** | **FIXED** | P3 (Power-Loss Durability Gap) | `settings-write`, `config-cache`, `consent-gate`, `checkpoint`, `keepwarm`, `next-actions`, `bridge-codex`, `bridge-cursor`, `bridge-other-hosts` | `_measure/lifecycle.py`, `hooks/run.py`, `codex_io.py`, `_measure/quality_archive.py`, `_measure/cache_policy.py`, `_measure/next_actions.py`, `cursor_read_cache.py` | `tests/test_state_machine_settings_write.py::test_defect_d14_settings_atomic_write_omits_fsync` |

## Found while completing the maps, December 2026 (29 Defects Fixed)

Each test below fails on the code before its fix.

| ID | Status | Severity | What went wrong | Map | Regression test |
|---|---|---|---|---|---|
| **D18** | **FIXED** | P1 | A refresh forgot which automatic saves were taken, so a once-per-session save repeated (up to 266 times in one session) | [quality-cache](quality-cache.md) | `tests/test_state_machine_quality_cache.py::test_every_field_a_save_leaves_is_carried` |
| **D19** | **FIXED** | P1 | One failing background job blocked every job behind it | [background-queue](background-queue.md) | `tests/test_state_machine_background_queue.py::test_a_job_that_raises_does_not_hold_up_the_rest` |
| **D20** | **FIXED** | P1 | A job that could not finish was retried thousands of times a second, by one worker after another | [background-queue](background-queue.md) | `tests/test_state_machine_background_queue.py::test_a_worker_gives_up_on_a_stuck_job_without_spinning_or_respawning` |
| **D21** | **FIXED** | P1 | A consent refresh could overwrite an opt-out made at the same moment | [consent-gate](consent-gate.md) | `tests/test_state_machine_consent_gate.py::test_legacy_backfill_preserves_concurrent_opt_out` |
| **D22** | **FIXED** | P1 | OpenCode: a migration cut short before its write-ahead log lost the newest rows for good | [opencode](opencode.md) | `opencode/src/util/env.datadir.test.ts` |
| **D23** | **FIXED** | P1 | A daily savings feature that lost money stayed on | [savings-levers](savings-levers.md) | `tests/test_state_machine_savings_levers.py::test_tool_loading_pauses_and_retries` |
| **D24** | **FIXED** | P1 | One action could be credited to two nudges | [savings-ledger](savings-ledger.md) | `tests/test_state_machine_savings_ledger.py::test_late_nudge_does_not_book_an_already_credited_boundary` |
| **D25** | **FIXED** | P2 | A savings job was dropped when its failure could not be recorded | [savings-ledger](savings-ledger.md) | `tests/test_state_machine_savings_ledger.py::test_failed_lever_job_survives_full_disk_until_quarantined` |
| **D26** | **FIXED** | P2 | A malformed job payload, or a busy receipt database, aborted the queue | [background-queue](background-queue.md) | `tests/test_state_machine_background_queue.py::test_malformed_payload_does_not_block_following_savings_job` |
| **D27** | **FIXED** | P2 | Two workers could both take over one stale worker lease | [background-queue](background-queue.md) | `tests/test_state_machine_background_queue.py::test_reclaiming_a_stale_lease_puts_back_one_that_replaced_it` |
| **D28** | **FIXED** | P2 | A killed trial stayed "running", and could be neither scored nor rerun | [trials](trials.md) | `tests/test_state_machine_trials.py::test_a_killed_trial_can_be_scored_or_run_again_but_never_counts_as_clean` |
| **D29** | **FIXED** | P2 | Promoting a cohort could overwrite a verdict being written | [trials](trials.md) | `tests/test_state_machine_trials.py::test_promotion_cannot_write_while_tripwire_lease_is_busy` |
| **D30** | **FIXED** | P2 | A half-written install baseline stayed damaged | [baselines](baselines.md) | `tests/test_state_machine_baselines.py::test_a_damaged_baseline_is_rebuilt_from_the_first_history_row` |
| **D31** | **FIXED** | P2 | People who had already trimmed their setup were offered the first audit again | [baselines](baselines.md) | `tests/test_state_machine_baselines.py::test_session_start_skips_audit_offer_after_recorded_trim` |
| **D32** | **FIXED** | P2 | A permanent dashboard install failure was never shown | [dashboard-daemon](dashboard-daemon.md) | `tests/test_state_machine_dashboard_daemon.py::test_fast_health_surfaces_sticky_daemon_install_failure` |
| **D33** | **FIXED** | P2 | Dashboard consent: overlapping writes lost one, damaged text crashed it, and a failed unset reported success | [dashboard-daemon](dashboard-daemon.md) | `tests/test_state_machine_dashboard_daemon.py::test_overlapping_daemon_consent_writes_keep_separate_staging_files` |
| **D34** | **FIXED** | P2 | A fleet audit of one host erased the findings of the others | [fleet](fleet.md) | `tests/test_state_machine_fleet.py::test_scoped_audit_preserves_other_hosts_findings` |
| **D35** | **FIXED** | P2 | Two fleet commands started together crashed in setup, or both counted a run as new | [fleet](fleet.md) | `tests/test_state_machine_fleet.py::test_two_fleet_commands_can_set_up_and_scan_at_once` |
| **D36** | **FIXED** | P2 | A late check could settle the reread of the next compaction | [postcompact](postcompact.md) | `tests/test_state_machine_postcompact.py::test_old_resolver_cannot_settle_the_next_compactions_reread` |
| **D37** | **FIXED** | P2 | A note was used up when the hook could not deliver it | [postcompact](postcompact.md) | `tests/test_state_machine_postcompact.py::test_invalid_hook_context_leaves_note_recoverable` |
| **D38** | **FIXED** | P2 | An interrupted lock left the skill-list policy unwritable | [savings-levers](savings-levers.md) | `tests/test_state_machine_savings_levers.py::test_listing_policy_can_write_after_interrupted_lock_creation` |
| **D39** | **FIXED** | P2 | A cut-short line in the routing history swallowed the next one | [savings-levers](savings-levers.md) | `tests/test_state_machine_savings_levers.py::test_routing_history_survives_an_interrupted_append` |
| **D40** | **FIXED** | P2 | Two hooks could show the same audit offer, and a malformed listing cache crashed its check | [savings-levers](savings-levers.md) | `tests/test_state_machine_savings_levers.py::test_audit_offer_requires_winning_the_marker_claim` |
| **D41** | **FIXED** | P2 | A malformed lease crashed whoever wanted it and was never swept | [lease-lock](lease-lock.md) | `tests/test_state_machine_lease_lock.py::test_non_object_owner_is_reclaimed_after_grace` |
| **D42** | **FIXED** | P2 | Malformed cohort, launch or server records crashed, or counted as proof | [cache-cohorts](cache-cohorts.md) | `tests/test_state_machine_cache_cohorts.py::test_malformed_launch_receipt_cannot_prove_attribution` |
| **D43** | **FIXED** | P2 | Malformed guard ledgers and failed receipt writes broke the guards, and old candidates were reused | [advice-guards](advice-guards.md) | `tests/test_state_machine_advice_guards.py::test_malformed_dedup_ledger_fails_open` |
| **D44** | **FIXED** | P2 | OpenClaw: pruning the event log dropped an event logged meanwhile | [openclaw](openclaw.md) | `openclaw/src/telemetry-prune.test.cjs` |
| **D45** | **FIXED** | P3 | The two hook routes waited 90 and 300 seconds between saves | [quality-cache](quality-cache.md) | `tests/test_state_machine_quality_cache.py::test_both_routes_wait_as_long_between_saves` |
| **D46** | **FIXED** | P3 | Failed jobs, receipts and diagnostics logs grew without limit | [background-queue](background-queue.md) | `tests/test_state_machine_background_queue.py::test_month_old_failures_and_receipts_go_but_not_while_a_job_waits` |
| **D47** | **FIXED** | P2 | A queue pass longer than 30 seconds let a second worker in | [background-queue](background-queue.md) | `tests/test_state_machine_background_queue.py::test_a_long_pass_does_not_let_a_second_worker_in` |
| **D48** | **FIXED** | P3 | A job published in a worker's last idle pass waited for the next producer | [background-queue](background-queue.md) | `tests/test_state_machine_background_queue.py::test_a_job_published_in_the_last_idle_pass_still_runs` |
| **D49** | **FIXED** | P2 | The runner of a trial was named outside its row, so an ending could disown the run that followed | [trials](trials.md) | `tests/test_state_machine_trials.py::test_the_owner_of_a_trial_lives_and_goes_with_its_run` |
| **D50** | **FIXED** | P2 | A line cut short in a log swallowed the next record, in nine places that write logs | [baselines](baselines.md) | `tests/test_state_machine_baselines.py::test_a_cut_line_never_swallows_the_next_record` |
| **D51** | **FIXED** | P2 | Two processes could repair a damaged baseline at once | [baselines](baselines.md) | `tests/test_state_machine_baselines.py::test_one_process_at_a_time_repairs_the_baseline` |
| **D52** | **FIXED** | P2 | A long project `.contextignore` pushed out the global one | [read-cache](read-cache.md) | `tests/test_state_machine_read_cache.py::test_a_long_project_ignore_list_keeps_the_global_one` |
| **D53** | **FIXED** | P3 | A failed tool call made by a script left no trace of the failure | [quality-cache](quality-cache.md) | `tests/test_state_machine_quality_cache.py::test_a_scripts_failed_call_still_counts_as_a_failure` |
| **D54** | **FIXED** | P2 | A check that had lost its claim could still book a reread saving | [postcompact](postcompact.md) | `tests/test_state_machine_postcompact.py::test_a_check_that_lost_its_claim_books_nothing` |
| **D55** | **FIXED** | P2 | OpenCode: a cut-short database at the new place counted as moved, and one bad file kept the others behind | [opencode](opencode.md) | `opencode/src/util/env.datadir.test.ts` |
| **D56** | **FIXED** | P2 | OpenCode: a move could replace, or take the log from, a database another process had already put in place | [opencode](opencode.md) | `opencode/src/util/env.datadir.test.ts` |
| **D57** | **FIXED** | P2 | OpenClaw: two processes pruning the event log at once could drop new events | [openclaw](openclaw.md) | `openclaw/src/telemetry-prune.test.cjs` |
| **D58** | **FIXED** | P3 | For some hours around midnight, "unused for 30 days" could be decided on 29 or 31, because local days were compared with UTC ones | [savings-levers](savings-levers.md) | `tests/test_usage_truth_matrix.py::test_f1_the_30_days_are_the_users_own_days` |
| **D59** | **FIXED** | P3 | A prompt in a new session, sent without a transcript path, could refresh and save the session that wrote last | [quality-cache](quality-cache.md) | `tests/test_hook_routes_agree.py::test_a_prompt_in_a_new_session_leaves_the_other_sessions_alone` |

---

## Detailed Defect Resolutions

### D1 (Rank 1, P0): Truncated `.session-end-flush.lock/owner` Permanently Deadlocks Flush Lock
- **Status**: **FIXED**
- **Machine**: [session-end-flush.md](session-end-flush.md)
- **Fixed in**: `skills/token-optimizer/scripts/_measure/session_flush_lock.py` (`acquire`)
- **Resolution**: When `owner` is empty, truncated, non-ASCII, or malformed, `acquire()` now falls back to `max(marker.stat().st_mtime, owner_path.stat().st_mtime)` against `max_age_seconds` (preserving live-PID protection for valid owners). Also publishes `owner` atomically via `.owner.<pid>.<nonce>.tmp` + `os.replace` and sweeps leftover `.owner.*.tmp` files before `rmdir`.
- **Regression test**: `tests/test_state_machine_session_end_flush.py::test_defect_d1_truncated_owner_permanently_deadlocks_flush_lock`
- **Escape analysis**: Crash-injection test creating a 0-byte `owner` file with backdated mtime and asserting `acquire()` reclaims it past `max_age_seconds`.

### D5 (Rank 2, P0): `_write_config_flag` Clobbers Corrupt `config.json`
- **Status**: **FIXED**
- **Machine**: [config-cache.md](config-cache.md), [consent-gate.md](consent-gate.md)
- **Fixed in**: `skills/token-optimizer/scripts/_measure/lifecycle.py` (`_write_config_flag`)
- **Resolution**: Fails closed without modifying disk whenever an existing `config.json` is a symlink, unreadable, corrupt JSON (`JSONDecodeError`), or non-dict JSON (returns `False`), or invalid UTF-8 (propagates `UnicodeDecodeError` while leaving `config.json` untouched, preserving the existing contract in `tests/test_config_write_unlocked_race.py::test_a_config_that_is_not_utf8_is_not_replaced`). Only initializes `{}` when `config.json` is genuinely absent.
- **Regression test**: `tests/test_state_machine_config_cache.py::test_defect_d5_write_config_flag_corrupt_clobber_and_invalid_utf8`
- **Escape analysis**: Corrupt-file test passing invalid UTF-8 bytes (`b"\xff\xfe..."`), truncated JSON with an existing opt-out, and non-dict JSON to `_write_config_flag`.

### D7 (Rank 3, P1): `dashboard_heal_claim.claim` Fails Open on Unwritable Directory
- **Status**: **FIXED**
- **Machine**: [session-end-flush.md](session-end-flush.md)
- **Fixed in**: `skills/token-optimizer/scripts/_measure/dashboard_heal_claim.py` (`claim`), `skills/token-optimizer/scripts/_measure/selfheal_guard.py` (`_write_backoff`)
- **Resolution**: Changed both `OSError` / guard-acquisition failure branches in `dashboard_heal_claim.claim()` to return `False` (fail-closed, preventing detached self-heal spawn storms on degraded/read-only `SNAPSHOT_DIR`). Also made `selfheal_guard._write_backoff()` atomic (`mkstemp` + `fsync` + `os.replace`) for I-SEF5. Updated `tests/test_dashboard_version_selfheal.py::test_heal_spawn_due_fails_closed` to match the documented fail-closed contract.
- **Regression tests**: `tests/test_state_machine_session_end_flush.py::test_defect_d7_dashboard_heal_claim_fails_open_on_unwritable_dir`, `tests/test_dashboard_version_selfheal.py::test_heal_spawn_due_fails_closed`
- **Escape analysis**: Unit test pointing `dashboard_heal_claim.claim` at an unwritable/blocked path and asserting `False`.

### D8 (Rank 4, P1): Corrupt `cold-guard` Marker Crashes `evaluate()` Instead of Failing Open
- **Status**: **FIXED**
- **Machine**: [cold-guard.md](cold-guard.md)
- **Fixed in**: `skills/token-optimizer/scripts/_measure/cold_guard.py` (`_maybe_marker`)
- **Resolution**: Broadened `_maybe_marker()` exception handling from `FileNotFoundError` to `(OSError, ValueError, UnicodeError)`, returning `{}` so corrupt/truncated/non-UTF-8 markers degrade cleanly instead of crashing `UserPromptSubmit`.
- **Regression test**: `tests/test_state_machine_cold_guard.py::test_defect_d8_corrupt_marker_breaks_evaluate_instead_of_failing_open`
- **Escape analysis**: Corrupt-JSON test on `<sha256(sid)>.json` before calling `cold_guard.evaluate()`.

### D2 (Rank 5, P1): Antigravity `handle_pre_invocation` Nudge Check-Then-Write Race & Swallowed Replace Error
- **Status**: **FIXED**
- **Machine**: [bridge-antigravity.md](bridge-antigravity.md)
- **Fixed in**: `skills/token-optimizer/scripts/antigravity_hook_bridge.py` (`_acquire_file_lock`, `_claim_nudge`, `_record_nudge`, `handle_pre_invocation`, `_fallback_restore`)
- **Resolution**: Added atomic `_claim_nudge(home, cid, threshold) -> bool` that holds an exclusive lock across re-read + check + `mkstemp` + `os.replace`, returning `False` if already sent or if persistence fails with `OSError`. `handle_pre_invocation` and `_fallback_restore` emit only when `_claim_nudge` returns `True`.
- **Regression test**: `tests/test_state_machine_bridge_antigravity.py::test_defect_d2_pre_invocation_duplicate_nudge_race_and_swallowed_replace_error`
- **Escape analysis**: Barrier-synchronized two-thread test plus `os.replace` `OSError` fail-closed check on `handle_pre_invocation`.

### D3 (Rank 6, P1): Antigravity `handle_stop` Concurrent Duplicate Rollup + Dashboard Spawns
- **Status**: **FIXED**
- **Machine**: [bridge-antigravity.md](bridge-antigravity.md)
- **Fixed in**: `skills/token-optimizer/scripts/antigravity_hook_bridge.py` (`_rollup_lease_is_fresh`, `_claim_rollup_lease`, `handle_stop`)
- **Resolution**: Added `_claim_rollup_lease(home)` wrapping lease freshness re-check and `_touch_rollup_lease(home)` under an exclusive `.rollup.lease.lock` file lock, failing closed if lock or touch fails.
- **Regression test**: `tests/test_state_machine_bridge_antigravity.py::test_defect_d3_concurrent_stop_duplicate_rollup_spawn`
- **Escape analysis**: Barrier-synchronized two-thread test on `handle_stop` asserting `len(spawns) == 2`.

### D10 (Rank 7, P1): `bump_reset_epoch` Corrupt-Value Heal Causes ABA Generation Rollback
- **Status**: **FIXED**
- **Machine**: [context-reset.md](context-reset.md), [read-cache.md](read-cache.md)
- **Fixed in**: `skills/token-optimizer/scripts/reset_epoch.py` (`_parse_valid_epoch`, `bump_reset_epoch`)
- **Resolution**: `bump_reset_epoch(conn)` reads the stored `reset_epoch` inside the open transaction, strictly validates non-negative integer strings, and on corruption heals to a strictly higher monotonic floor `max(time.time_ns(), _LAST_HEAL_EPOCH + 1, 1_000_000_000)` instead of `CAST('corrupt' AS INTEGER) + 1 = 1`.
- **Regression test**: `tests/test_state_machine_context_reset.py::test_defect_d10_corrupt_epoch_heal_aba_rollback`
- **Escape analysis**: Corruption test injecting non-numeric `reset_epoch` after epoch 2 and verifying the healed epoch is `> 2` and rejects a stale epoch-1 writer.

### D16 (Rank 8, P1): `codemap_hint.warm_index` Leaks `.building` Lock on Spawn Failure (300 s Liveness Stall)
- **Status**: **FIXED**
- **Machine**: [codemap-index.md](codemap-index.md)
- **Fixed in**: `skills/token-optimizer/scripts/codemap_hint.py` (`warm_index`)
- **Resolution**: When `spawn_detached` returns `None` or raises, `warm_index()` immediately unlinks `.building` and returns `False` so subsequent hooks can retry without waiting 300 s.
- **Regression test**: `tests/test_state_machine_codemap_index.py::test_defect_d16_failed_spawn_leaks_building_lock`
- **Escape analysis**: Test mocking `spawn_detached` returning `None` and asserting `not lock.exists()`.

### D15 (Rank 9, P2): `codemap_hint.warm_index` Non-Atomic Lock Check-Then-Write Permits Duplicate Indexers
- **Status**: **FIXED**
- **Machine**: [codemap-index.md](codemap-index.md)
- **Fixed in**: `skills/token-optimizer/scripts/codemap_hint.py` (`_claim_building_lock`, `warm_index`)
- **Resolution**: Replaced `lock.write_text(...)` with `_claim_building_lock(lock)` using `O_WRONLY | O_CREAT | O_EXCL` and hardlink-pin + rename-verify stale reclaim so concurrent hooks spawn at most one background indexer.
- **Regression test**: `tests/test_state_machine_codemap_index.py::test_defect_d15_warm_index_concurrent_duplicate_spawn`
- **Escape analysis**: Barrier-synchronized two-thread test on `warm_index()` asserting `len(spawns) == 1`.

### D4 (Rank 10, P2): `config_cache.read` Stale Hit on Same-Size Same-Mtime Atomic Replace
- **Status**: **FIXED**
- **Machine**: [config-cache.md](config-cache.md)
- **Fixed in**: `skills/token-optimizer/scripts/_measure/config_cache.py` (`read`)
- **Resolution**: Added `stat.st_dev` and `stat.st_ino` to the `_cache` key `(str(path), stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_size)` with zero extra syscalls.
- **Regression test**: `tests/test_state_machine_config_cache.py::test_defect_d4_stale_read_on_same_size_same_mtime_atomic_replace`
- **Escape analysis**: Test replacing `config.json` with an equal-length file backdated to the exact same `st_mtime_ns` and asserting `config_cache.read` observes the new content.

### D6 (Rank 11, P2): Fixed Shared Temp Filenames Collide Under Concurrent Writers
- **Status**: **FIXED**
- **Machine**: [checkpoint.md](checkpoint.md), [trends-cursors.md](trends-cursors.md)
- **Fixed in**: `skills/token-optimizer/scripts/_measure/continuity.py` (`_write_resumable_flag`), `skills/token-optimizer/scripts/codemap_ledger.py` (`_write_pending`)
- **Resolution**: Switched both writers from fixed `.json.tmp` / `pending.tmp` paths to unique per-write `tempfile.mkstemp(...)` files in the target parent directory with `finally` orphan cleanup.
- **Regression tests**:
  - `tests/test_state_machine_checkpoint.py::test_defect_d6_resumable_flag_uses_fixed_shared_temp_file`
  - `tests/test_state_machine_trends_cursors.py::test_defect_d6_codemap_write_pending_fixed_temp_collision`
- **Escape analysis**: Replace-spy tests asserting consecutive writes use distinct unique temp filenames.

### D9 (Rank 12, P2): `module_runner._take_compile_lock` Blind Pathname Unlink on Stale Reclaim
- **Status**: **FIXED**
- **Machine**: [cold-compile-gate.md](cold-compile-gate.md)
- **Fixed in**: `hooks/module_runner.py` (`_take_compile_lock`)
- **Resolution**: Replaced unconditional `os.unlink(lock)` with inode-verified hardlink-pin + unique `os.rename(lock, victim)` + `os.samestat` verification (restoring a racing winner's fresh lock via `os.link` if moved).
- **Regression tests**:
  - `tests/test_state_machine_cold_compile_gate.py::test_defect_d9_concurrent_stale_lock_takeover_single_winner`
  - `tests/test_state_machine_cold_compile_gate.py::test_d9_rename_interleaving_restores_winner_fresh_lock`
- **Escape analysis**: Both unlink-interleaving and rename-interleaving takeover tests asserting strictly 1 winner and intact fresh lock inode.

### D13 (Rank 13, P2): `thrash_guard.check` Falls Through to Unlocked RMW When `BEGIN IMMEDIATE` Fails
- **Status**: **FIXED**
- **Machine**: [thrash-guard.md](thrash-guard.md)
- **Fixed in**: `skills/token-optimizer/scripts/thrash_guard.py` (`_atomic_streak_upsert`, `check`)
- **Resolution**: When `BEGIN IMMEDIATE` fails under lock contention, `check()` no longer executes an unlocked Python-computed `INSERT OR REPLACE`; instead it runs a single-statement atomic SQL `INSERT ... ON CONFLICT(command_hash) DO UPDATE` that computes all three streak counters directly against the live committed row.
- **Regression test**: `tests/test_state_machine_thrash_guard.py::test_defect_d13_unlocked_rmw_when_begin_immediate_fails`
- **Escape analysis**: Test injecting `OperationalError("database is locked")` on `BEGIN IMMEDIATE` while a sibling writer commits `streak=2`, asserting final `streak == 3`.

### D17 (Rank 14, P2): `next_actions` Unlocked Read-Modify-Write on `next_declined.json`
- **Status**: **FIXED**
- **Machine**: [next-actions.md](next-actions.md)
- **Fixed in**: `skills/token-optimizer/scripts/_measure/next_actions.py` (`main`, `on_savings_refresh`)
- **Resolution**: Serialized `next_declined.json` mutations under `_exclusive(directory / '.next_declined.lock', timeout=5.0)` and `next_action_history.json` / `next_action.json` updates under `_exclusive(directory / '.next_action_history.lock', timeout=5.0)`.
- **Regression test**: `tests/test_state_machine_next_actions.py::test_defect_d17_concurrent_declines_lose_update`
- **Escape analysis**: Barrier-synchronized two-thread test declining two distinct action IDs and asserting both survive.

### D11 (Rank 15, P2): `runtime_env._store_ancestor_negative` Per-PID Temp File Collides Across Threads
- **Status**: **FIXED**
- **Machine**: [install-pointer.md](install-pointer.md)
- **Fixed in**: `skills/token-optimizer/scripts/runtime_env.py` (`_store_ancestor_negative`)
- **Resolution**: Serialized in-process updates with a lazy `threading.Lock` and replaced the fixed per-PID temp filename with an `O_CREAT | O_EXCL` temp file carrying an `os.urandom(8).hex()` nonce (zero net line growth on `runtime_env.py`).
- **Regression test**: `tests/test_state_machine_install_pointer.py::test_defect_d11_ancestor_cache_concurrent_threads_temp_collision`
- **Escape analysis**: Two-write replace-spy test asserting unique non-PID temp filenames.

### D12 (Rank 16, P3): Cursor & Grok `_sweep_stale_locks` Leak Aged `.reclaim-*` Artifacts Forever
- **Status**: **FIXED**
- **Machine**: [bridge-cursor.md](bridge-cursor.md), [bridge-other-hosts.md](bridge-other-hosts.md), [lease-lock.md](lease-lock.md)
- **Fixed in**: `skills/token-optimizer/scripts/cursor_bridge_rollup.py` (`_sweep_stale_locks`), `skills/token-optimizer/scripts/grok_hook_bridge.py` (`_sweep_stale_locks`)
- **Resolution**: Added `.*.lock.reclaim-*` and `.*.lock.stale-*` globs to both sweepers so all `LeaseLock` crash artifacts are cleaned after `_STALE_LOCK_SECS`.
- **Regression tests**:
  - `tests/test_state_machine_bridge_cursor.py::test_defect_d12_sweep_stale_locks_misses_reclaim_artifacts`
  - `tests/test_state_machine_bridge_other_hosts.py::test_defect_d12_grok_sweep_stale_locks_misses_reclaim_artifacts`
- **Escape analysis**: Sweeper unit tests seeding aged `.reclaim-*` artifacts and asserting removal.

### D14 (Rank 17, P3): Atomic JSON/TOML Writers Omit `os.fsync` on Temp File and Parent Directory
- **Status**: **FIXED** (with documented hot-path exceptions)
- **Machine**: [settings-write.md](settings-write.md), [config-cache.md](config-cache.md), [consent-gate.md](consent-gate.md), [checkpoint.md](checkpoint.md), [keepwarm.md](keepwarm.md), [next-actions.md](next-actions.md), [bridge-codex.md](bridge-codex.md), [bridge-cursor.md](bridge-cursor.md), [bridge-other-hosts.md](bridge-other-hosts.md)
- **Fixed in**: `_measure/lifecycle.py` (`_write_settings_atomic_locked`, `_write_config_flag`), `hooks/run.py` (legacy consent backfill), `codex_io.py` (`atomic_write` -> covers Codex/Grok/Cursor/Copilot JSON & TOML with `durable=True` default), `_measure/quality_archive.py` (`_write_checkpoint_atomic`), `_measure/cache_policy.py` (tripwire/tick/promotion/subagent sidecars), `_measure/next_actions.py` (`_write`), `cursor_read_cache.py` (`.epoch` + fingerprint store).
- **Resolution**: Every durable atomic writer now flushes and calls `os.fsync(fd)` on the temp file before `os.replace`, followed by best-effort POSIX parent-directory `os.fsync(dir_fd)` after rename.
- **Intentional hot-path exceptions (existing latency contracts)**:
  - `archive_result._atomic_write_json` (MCP PostToolUse publication): intentionally does NOT call `os.fsync`, per `tests/test_mcp_recovery_contract.py::test_mcp_publication_never_forces_temporary_files_to_disk` (commit `e522c055`). Archive entries are per-session ephemeral cache files written on the synchronous PostToolUse hot path where `fsync` stalls risk host timeouts, and the replacement pointer is emitted only after `os.replace` finishes so power loss never hands the model a dangling pointer.
  - `injection._write_atomic` and `injection._save_policy` (routing instruction injection): pass `durable=False` to `codex_io.atomic_write`, per `tests/test_routing_mutation_guards.py::test_changed_routing_does_not_fsync` (commit `2f47aee2`). Routing injection coordinates live hooks with a non-durable lease (`durable=False`) and regenerates managed blocks on the next SessionStart.
- **Regression test**: `tests/test_state_machine_settings_write.py::test_defect_d14_settings_atomic_write_omits_fsync`
- **Escape analysis**: `os.fsync` spy test verifying `>= 2` fsync calls (temp file + parent dir) across `_write_settings_atomic_locked`, `codex_io.atomic_write`, `_write_checkpoint_atomic`, and `next_actions._write`.
