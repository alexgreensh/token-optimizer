# Token Optimizer Durable State Machines

This directory maps every piece of durable and cross-hook state in Token Optimizer.
Each short-lived hook process communicates with the next process exclusively through
files, markers, locks, queues, caches, and SQLite tables on disk. Every store below
is specified as an explicit state machine with named states, allowed transitions,
invariants, crash behavior, concurrency behavior, lifecycle handling (`/clear`,
compaction, `SessionEnd`, `uninstall`), and recovery rules.

Any flag combination or on-disk shape outside a machine's named states is a bug.
Every defect found while mapping is fixed and listed in [DEFECTS.md](DEFECTS.md) with its regression test.

`scripts/check_state_maps.py` keeps this true, and runs with the tests. It fails when code names a
table or state file that no map covers, when a diagram has a state nobody can reach or leave, when a
map cites a test that is gone, or when a map is missing below.

## 1. Inventory (39 State Machines)

| # | Name | Owner Module(s) | File Path Pattern(s) | Writers | Readers | Hooks Touching It | Doc & Tests |
|---|---|---|---|---|---|---|---|
| 1 | `lease-lock` | `hook_runtime.py`, `_measure/lease_candidate_cleanup.py`, `_measure/quality_archive.py` | `<dir>/<name>`, `.<name>.candidate-<nonce>`, `.<name>.reclaim-<sha256>`, `.<name>.stale-<rand>`, `*.qlease`, `*.qlock`, `.qlease-sweep-last` | `LeaseLock.acquire/release`, `_sweep_stale_leases`, `archive_retention.sweep_stale_lock_candidates` | `LeaseLock._read_owner`, `_sweep_qlease_is_stale` | All hooks acquiring settings, config, archive, quality, cold-guard, keepwarm, or bridge leases | [lease-lock.md](lease-lock.md), `test_state_machine_lease_lock.py` |
| 2 | `cold-compile-gate` | `hooks/module_runner.py`, `hooks/run.py` | `<pycache>/.token-optimizer-compile.lock`, `<pycache>/.token-optimizer-compile.failed`, `<tmp>/.token-optimizer-ro-pyc-<tag>`, `<cache>/token-optimizer/pycache/` | `_take_compile_lock`, detached `_COMPILER_SOURCE`, `_warn_readonly_scripts_dir_once` | `_measure_bytecode_ready`, `_bytecode_fresh`, `_compile_failed_for` | `SessionStart`, `UserPromptSubmit`, `Stop`, `PreCompact`, `StopFailure`, `PostCompact`, Codex hooks | [cold-compile-gate.md](cold-compile-gate.md), `test_state_machine_cold_compile_gate.py` |
| 3 | `consent-gate` | `hooks/run.py`, `hooks/sessionstart_runner.py`, `hooks/userpromptsubmit_runner.py`, `plugin_env.py`, `_measure/lifecycle.py`, `_measure/cli.py` | `<data>/config/config.json`, `<runtime>/token-optimizer/config.json`, `<snap>/consent_diagnostics.log`, `<claude>/settings.json` (`enabledPlugins`) | `run._check_consent` (legacy backfill), `ensure-health`, `measure.py consent` | `run._check_consent`, `run._own_runtime_choice`, `plugin_env.runtime_opted_out`, `run._plugin_disabled_by_host` | Every hook dispatched through `hooks/run.py` | [consent-gate.md](consent-gate.md), `test_state_machine_consent_gate.py` |
| 4 | `config-cache` | `_measure/config_cache.py`, `config_mutation.py`, `_measure/lifecycle.py`, `plugin_env.py` | `<config>/config.json`, `.config.lease`, in-process `_cache` & `_load_version` LRU | `lifecycle._write_config_flag`, `config_cache.clear`, `config_mutation.mutate_config` | `config_cache.read`, `config_cache.approval_path`, `plugin_env.is_v5_flag_enabled` | `SessionStart`, `UserPromptSubmit`, `PostToolUse`, `PreToolUse`, CLI/dashboard | [config-cache.md](config-cache.md), `test_state_machine_config_cache.py` |
| 5 | `install-pointer` | `plugin_env.py`, `install_reconcile.py`, `runtime_env.py`, `*_install.py`, `devin_install.py` | `<claude>/plugins/installed_plugins.json`, `known_marketplaces.json`, `plugins/data/token-optimizer-*`, `.<name>.reclaiming-*`, `orphan-reclamation.log`, `<bridge>/measure-path`, `<cache>/ancestor-scan-v2.json`, `<devin>/install.json`, `pending-install.json` | `install_reconcile.detect_and_reconcile`, `reconcile_uninstall`, `plugin_env.reclaim_orphaned_plugin_data_dirs`, `runtime_env._store_ancestor_negative`, per-host installers | `plugin_env.resolve_plugin_data_dir`, `resolve_claude_plugin_data_env`, `runtime_env._ancestor_negative_cached`, bridge `_locate_measure_py` | Every hook (path resolution), `SessionStart` (`ensure-health`), `SessionEnd` (orphan reclaim), per-host `Stop` | [install-pointer.md](install-pointer.md), `test_state_machine_install_pointer.py` |
| 6 | `settings-write` | `_measure/lifecycle.py`, `settings_backup.py`, `hook_provenance.py`, `config_mutation.py`, `codex_io.py` | `<claude>/settings.json`, `.settings.lease`, `settings_heal/hook_provenance.json`, `.flock`, `.pending/<sha256>`, `highwater.json`, `highwater.meta.json`, `heal_log.jsonl`, `settings-lease-denials.log` | `_write_settings_atomic`, `config_mutation.mutate_config`, `hook_provenance.record_written/_queue`, `settings_backup` | `_read_settings_json_checked`, `hook_provenance.Provenance`, `settings_backup` | `SessionStart` (`ensure-health`), `UserPromptSubmit`, `PostToolUse` (self-heal), CLI `setup-*`/`cleanup` | [settings-write.md](settings-write.md), `test_state_machine_settings_write.py` |
| 7 | `session-store` | `session_store.py`, `session_store_guard.py`, `_measure/session_store_spool.py`, `activity_tracker.py` | `<snap>/session-store/<sid>.db` (+ `-wal`, `-shm`), `<sid>.spool/*.writing`, `*.pending`, `*.deferred`, SQLite tables (`file_reads`, `tool_outputs`, `tool_outputs_fts`, `command_outputs`, `command_run_streaks`, `cached_content`, `session_meta`, `context_intel_events`, `activity_log`, `hint_serves`, `spool_receipts`) | `SessionStore.*`, `session_store_spool.enqueue/drain`, `context_intel`, `read_cache`, `thrash_guard`, `archive_result` | `read_cache`, `thrash_guard`, `continuity`, `session_store_spool.hint_epoch`, `cleanup_old_stores` | `PreToolUse:Read`, `PostToolUse`, `PreCompact`, `SessionStart`, `Stop`, `SessionEnd` | [session-store.md](session-store.md), `test_state_machine_session_store.py` |
| 8 | `context-reset` | `reset_epoch.py`, `_measure/context_reset_marker.py`, `compact_markers.py`, `session_store.py`, `read_cache.py` | `session_meta.reset_epoch`, `<snap>/session-store/<sid>.resets/*.pending`, `*.retry`, `<snap>/tool-archive/.context-reset-<sid>`, `.context-reset-<sid>.pending/*.reset`, `.context-reset-guard-<0..f>`, `session_meta._compact_scan_cursor` | `SessionStore.reset_context_state`, `clear_file_entries`, `defer_context_reset`, `context_reset_marker.publish`, `read_cache._scan_for_compaction` | `ResetEpochMixin.upsert_file_entry`, `apply_deferred_resets`, `context_reset_marker.latest`, `refetch_guard.context_reset_at` | `PreToolUse:Read`, `PreCompact`, `SessionStart` (`compact`/`clear`), `CwdChanged`, `PostToolUse` (MCP repeat) | [context-reset.md](context-reset.md), `test_state_machine_context_reset.py` |
| 9 | `read-cache` | `read_cache.py`, `reset_epoch.py`, `compact_markers.py`, `read_delivery.py`, `read_savings.py`, `delta_diff.py` | `session-store/<sid>.db` (`file_reads`, `cached_content`, `session_meta`), `<snap>/cohort_tripwire.json`, `<snap>/read-cache/decisions/<sid>.jsonl` | `read_cache.handle_read`, `handle_invalidate`, `handle_clear_compacted`, `_check_escape_hatch`, `trends.evaluate_cohort_tripwire` | `read_cache.handle_read`, `_demoted_cohorts`, `read_delivery` | `PreToolUse:Read`, `PostToolUse:Edit/Write/MultiEdit/NotebookEdit`, `PreCompact`, `SessionStart`, `CwdChanged` | [read-cache.md](read-cache.md), `test_state_machine_read_cache.py` |
| 10 | `tool-archive` | `archive_result.py`, `archive_retention.py`, `archive_verify.py`, `refetch_fingerprint.py` | `<snap>/tool-archive/<sid>/<key>.json`, `manifest.jsonl`, `.active`, `tool-archive/.locks/.<sid>.lease`, `<snap>/.archive-cleanup.lease`, `.archive-cleanup.last` | `archive_result.archive_result`, `archive_original`, `archive_retention.write_protected_entry`, `prune_session_entries`, `cleanup_old_archives` | `archive_result.archive_entry_exists`, `expand`, `refetch_guard`, `archive_verify` | `PostToolUse` (Bash/PowerShell/Read/Glob/Grep/Agent/MCP), `PreToolUse:Read` (first-read preserve), `SessionEnd` flush | [tool-archive.md](tool-archive.md), `test_state_machine_tool_archive.py` |
| 11 | `refetch-guard` | `refetch_guard.py`, `refetch_fingerprint.py`, `_measure/mcp_archive_tripwire.py` | Reads `tool-archive/<sid>/manifest.jsonl`, `<key>.json`, `.context-reset-<sid>`, `<snap>/trends.db` (`mcp_archive_tripwire`, learned live-state) | `archive_result` (writes manifest & entries), `mcp_archive_tripwire` (updates demotion state), `context_reset_marker` | `refetch_guard.repeat_pointer`, `repeat_or`, `_lookup_archived`, `refetch_guard` (PreToolUse neutral) | `PreToolUse:mcp__.*`, `PostToolUse:mcp__.*` | [refetch-guard.md](refetch-guard.md), `test_state_machine_refetch_guard.py` |
| 12 | `thrash-guard` | `thrash_guard.py`, `session_store.py`, `cursor_thrash.py` | `session-store/<store_id>.db` (`command_run_streaks`), bare `session-store/<sid>.db` (`activity_log`) | `thrash_guard.check`, `SessionStore.upsert_command_streak` | `thrash_guard.check`, `SessionStore.get_command_streak`, `_workspace_changed_since` | `PostToolUse:Bash`, `PostToolUseFailure:Bash`, Cursor `postToolUse:Shell` | [thrash-guard.md](thrash-guard.md), `test_state_machine_thrash_guard.py` |
| 13 | `quality-cache` | `quality_cache_gate.py`, `_measure/quality_archive.py`, `_measure/continuity.py`, `context_pressure.py`, `quality_silence.py`, `statusline.js` | `<qdir>/quality-cache-<sid>.json`, `.quality-cache-throttle-<id>`, `.quality-cache-<sid>.qlease`, `.qlease-sweep-last`, `once-<tag>-<sid>.json`, `live-fill.json`, `rate-limits.json`, `prompt-cache-<sid>.json`, `compact_advice_cache.json` | `quality_archive.quality_cache`, `continuity._ran_once_this_session`, `_mark_ran_this_session`, `statusline.js` | `quality_cache_gate._tick_due`, `statusline.js`, `context_pressure`, `userpromptsubmit_runner`, `sessionstart_runner`, `stop_runner` | `SessionStart`, `UserPromptSubmit`, `PostToolUse`, `PostCompact`, `Stop` | [quality-cache.md](quality-cache.md), `test_state_machine_quality_cache.py` |
| 14 | `cold-guard` | `_measure/cold_guard.py` | `<snap>/cold-guard/<sha256(sid)>.json`, `<snap>/cold-guard/.markers.lease`, `<snap>/trends.db` (`savings_events`, `mod_fresh_receipts`) | `cold_guard.evaluate`, `_late_decision`, `_publish`, `resolve`, `_prune` | `cold_guard.evaluate`, `resolve`, `estimate` | `UserPromptSubmit`, `SessionEnd` / savings refresh | [cold-guard.md](cold-guard.md), `test_state_machine_cold_guard.py` |
| 15 | `checkpoint` | `_measure/continuity.py`, `_measure/checkpoint_retention.py`, `checkpoint_state.py`, `_measure/quality_archive.py` | `<qdir>/checkpoints/<sid>-<ts>[-trigger].md`, `.json`, `<qdir>/resumable-<sid>.json`, `<snap>/checkpoint-events.jsonl`, `once-compact-restore-new-session-<sid>.json`, `resume-dedup-*` | `compact_capture`, `checkpoint_trigger`, `_write_resumable_flag`, `_cleanup_checkpoints`, `_rotate_checkpoint_events`, `_clear_resume_dedup_markers` | `compact_restore`, `_continuity_prompt_hint`, `list_checkpoints`, `_order_checkpoints_for_restore` | `PreToolUse:Agent/Task`, `PreCompact`, `Stop`, `StopFailure`, `SessionStart`, `UserPromptSubmit` | [checkpoint.md](checkpoint.md), `test_state_machine_checkpoint.py` |
| 16 | `keepwarm` | `_measure/cache_policy.py`, `_measure/keepwarm_rearm.py`, `_measure/keepwarm_safety.py`, `_measure/keepwarm_budget.py`, `_measure/keepwarm_auto.py` | `config.json` (`keepwarm_*`), `<snap>/keepwarm_tripwire.json`, `.keepwarm_tripwire.lock.lease`, `keepwarm_pauses_v2.jsonl`, `keepwarm_ledger.jsonl`, `kw2-stop-*`, `kw2-ended-<hash>`, `kw2-ends/*`, `kw2-owner-<hash>`, `.keepwarm-pauses-v2.lock`, `.kw2-imported`, `keepwarm_return_history.json` | `keepwarm_mark_asked/disable`, `evaluate_keepwarm_tripwire`, `keepwarm_tripwire_repromote`, `write_keepwarm_arm_record`, `keepwarm_rearm.publish_arm/recover_pending`, `keepwarm_safety.mark_ended/session_owner`, `keepwarm_tick` | `keepwarm_consent`, `keepwarm_tripwire_mode`, `keepwarm_policy_decision`, `keepwarm_safety.session_ended`, `keepwarm_budget.notice` | `SessionStart` (notice), `Stop` (arm), `SessionEnd` (`mark_ended`), detached scheduler tick | [keepwarm.md](keepwarm.md), `test_state_machine_keepwarm.py` |
| 17 | `session-end-flush` | `session_end.py`, `_measure/lifecycle.py`, `_measure/session_flush_lock.py`, `_measure/dashboard_heal_claim.py`, `_measure/selfheal_guard.py`, `_measure/status_bar_lock.py`, `_measure/status_bar_refresh.py` | `<snap>/.session-end-flush.lock/owner`, `.session-end-flush.guard`, `.last-session-end-refresh`, `.initial-backfill-attempts`, `.initial-backfill-done`, `dashboard.hook.backoff`, `dashboard.heal.lock`, `dashboard.heal.claim.guard`, `dashboard.heal.backoff`, `dashboard.selfheal.build.lock`, `global.json`, `global.refresh.lock` | `session_flush_lock.acquire/release`, `_run_session_end_flush_worker`, `dashboard_heal_claim.claim`, `selfheal_guard._write_backoff`, `status_bar_lock.acquire/adopt/release` | `_session_refresh_due`, `_dashboard_hook_backoff_active`, `selfheal_guard.backoff_active`, `_dashboard_selfheal_inflight` | `Stop`, `SessionEnd`, detached flush/self-heal/status-bar workers | [session-end-flush.md](session-end-flush.md), `test_state_machine_session_end_flush.py` |
| 18 | `trends-cursors` | `_measure/sessions.py`, `_measure/trends.py`, `_measure/upgrade_drain_control.py`, `_measure/compression_scan_checkpoint.py`, `_measure/holdout_fallback.py`, `holdout.py`, `codemap_ledger.py`, `_measure/connector_cache.py` | `<snap>/trends.db` (`session_log`, `usage_request_claims`, `token_optimizer_meta`, `transcript_backfill_progress`, `compression_fixture_scan_progress`, `schema_migrations`, `holdout_sessions`, `codemap_events`, `codemap_reads`), `upgrade-drain.lock`, `.holdout-pending/<sid>.json`, `codemap/pending.json`, `codemap/followups/*.json`, `connector-records-v1.db` | `collect_sessions`, `upgrade_drain_control.*`, `FixtureScan.calls`, `holdout_fallback.claim/sweep`, `codemap_ledger.log_lookup/note_read/resolve_pending` | `dashboard`, `savings`, `holdout_fallback.read`, `codemap_ledger.summary` | `PreToolUse:Read` (`codemap_ledger.note_read`), `SessionEnd` flush, `Stop`, CLI `collect`/`dashboard` | [trends-cursors.md](trends-cursors.md), `test_state_machine_trends_cursors.py` |
| 19 | `bridge-codex` | `codex_hook_bridge.py`, `codex_io.py`, `codex_install.py`, `codex_state.py`, `codex_log_index.py`, `codex_compact_prompt.py` | `<codex>/token-optimizer/codex-subagents-<sid>.jsonl`, `<codex>/config.toml`, `.codex-config.lease`, `<codex>/hooks.json`, `codex-compact-prompt.md`, `codex-log-index.db`, `hook-status.json` | `codex_hook_bridge._record_subagent_event`, `codex_io.edit_install_config`, `codex_install`, `codex_log_index` | `codex_hook_bridge._open_subagent_count`, `codex_doctor`, `codex_state` | Codex `SessionStart`, `UserPromptSubmit`, `SubagentStart`, `SubagentStop` | [bridge-codex.md](bridge-codex.md), `test_state_machine_bridge_codex.py` |
| 20 | `bridge-cursor` | `cursor_hook_bridge.py`, `cursor_bridge_rollup.py`, `cursor_read_cache.py`, `cursor_bridge_rewrite.py`, `cursor_bridge_checkpoint.py`, `cursor_install.py` | `<cursor>/token-optimizer/sessions/<sid>.json`, `.locks/<sid>.lock`, `.locks/.stop-rollup.lock`, `.stop-rollup-last.json`, `observed-events.jsonl`, `read-cache.json`, `read-fingerprints/<sid>.json`, `.epoch`, `pending-rewrites/<sid>--<tuid>.json`, `restore-context/` | `cursor_hook_bridge._update_tally/_claim_restore/_record_observed`, `cursor_bridge_rollup._stop_rollup_due_locked`, `cursor_read_cache.evaluate/confirm_read/clear_session_reads`, `cursor_bridge_rewrite._stage_pending_rewrite` | `cursor_hook_bridge`, `cursor_read_cache`, `cursor_doctor`, `cursor_statusline` | Cursor `sessionStart`, `preToolUse`, `postToolUse`, `preCompact`, `stop`, `sessionEnd` | [bridge-cursor.md](bridge-cursor.md), `test_state_machine_bridge_cursor.py` |
| 21 | `bridge-antigravity` | `antigravity_hook_bridge.py`, `antigravity_install.py`, `antigravity_state.py` | `<agy>/token-optimizer/config.json`, `nudge-state/<cid>.json`, `.<cid>.json.lock`, `rollup.lease`, `restore-context.md`, `<plugin>/measure-path`, `conversation_summaries.db` | `antigravity_hook_bridge._record_nudge/_touch_rollup_lease`, `antigravity_install`, `antigravity-rollup` | `antigravity_hook_bridge._consent_ok/_nudge_already_sent/_rollup_lease_held/_read_restore_text`, `antigravity_doctor` | Antigravity `session-start`, `pre-invocation`, `pre-tool-use`, `stop` | [bridge-antigravity.md](bridge-antigravity.md), `test_state_machine_bridge_antigravity.py` |
| 22 | `bridge-other-hosts` | `copilot_hook_bridge.py`, `grok_hook_bridge.py`, `hermes_hook_bridge.py`, `devin_install.py`, `devin_state.py`, `devin_hooks.py` | Copilot: `inflight-<sid>.json`, `capabilities.json`, `restore-context.md`; Grok: `inflight-<sid>.json`, `.stop-rollup-last.json`, `.stop-rollup.lock`, `observed-events.jsonl`; Hermes: `hook-delivery.json`, `desktop-bar-owned.json`; Devin: `install.json`, `pending-install.json`, `consent.json`, `complete.json`, `install.lock`, `metrics.db` | Respective host bridges and installers | Respective host bridges and doctors | Copilot, Grok, Hermes, Devin lifecycle hooks | [bridge-other-hosts.md](bridge-other-hosts.md), `test_state_machine_bridge_other_hosts.py` |
| 23 | `report-work` | `_measure/report_work.py` | `<snap>/report-work.lock`, `<snap>/report-inputs.db` (+ `-wal`, `-shm`), `trends.db` (`report_sources`, `report_metrics`), `<dir>/.DO-NOT-DELETE` | `report_work.single_flight`, `Pass.connect`, `cached`, `session_versions`, `remember`, `prune` | `report_work.guarded`, `cached`, `indexed`, `metric_candidates`, `pending_migrations` | Indirectly via `SessionStart`/`Stop`/`SessionEnd` (`explicit_hook()` defers heavy scans) & CLI/daemon report passes | [report-work.md](report-work.md), `test_state_machine_report_work.py` |
| 24 | `next-actions` | `_measure/next_actions.py`, `_measure/apply_safe.py` | `<snap>/next_report.json`, `next_apply_plan.json`, `next_declined.json`, `next_action.json`, `next_action_history.json`, `next_refresh.lock`, `next_refresh_pid.json`, `apply_safe_receipts.jsonl` | `next_actions._refresh`, `main` (`decline`/`restore`), `on_savings_refresh`, `_start_refresh`, `apply_safe` | `next_actions._foreground_report`, `status_action`, `_result`, `status_bar_refresh` | `SessionEnd` savings refresh (`on_savings_refresh`), status bar (`status_action`), CLI `next` / `apply-safe` | [next-actions.md](next-actions.md), `test_state_machine_next_actions.py` |
| 25 | `codemap-index` | `codemap_hint.py`, `codemap_index.py`, `codemap.py` | `<snap>/codemap/<hash>.db` (+ `-wal`, `-shm`), `<hash>.building`, `hint-<sha256>`, `.legacy-cleanup-timestamp` | `codemap_index.open_synced`, `_discard_index_file`, `codemap_hint.warm_index`, `session_text`, `cleanup_old_indexes_daily` | `codemap_hint.warm_index`, `hint_text`, `session_text`, `codemap_index.CodeIndex`, `read_cache._codemap` | `SessionStart`, `SubagentStart`, `PreToolUse:Read` (re-read outline), `SessionEnd` (daily cleanup) | [codemap-index.md](codemap-index.md), `test_state_machine_codemap_index.py` |
| 26 | `hook-worker` | `hooks/hook_client.pl`, `hooks/hook_worker.py` | `<cache>/token-optimizer/hook-worker/w<hash>` (socket), `.lock`, `.try`, `off` | `hook_client.pl` (`.try`), `hook_worker.serve` | `hook_client.pl`, `hook_worker._supervise` | Every command in `hooks/hooks.json` (macOS, Linux) | [hook-worker.md](hook-worker.md)<br>`tests/test_hook_worker.py`, `tests/test_hook_worker_parity.py` |
| 27 | `advice-guards` | `attachment_guard.py`, `task_boundary_guard.py`, `deterministic_candidates.py`, `read_cache.py` | `.guard.lease`, `unexpected_tool_invocations.jsonl`, `deterministic-candidates-cache.json`, `trends.db` (`attachment_guard_receipts`, `task_boundary_receipts`) | The guards, when advice is shown and settled | The guards, savings | `UserPromptSubmit`, `PreToolUse:Read`, `SessionEnd` | [advice-guards.md](advice-guards.md), `test_state_machine_advice_guards.py` |
| 28 | `background-queue` | `hook_bg_queue.py`, `coverage_funnel.py`, `_measure/structure_funnel.py` | `session-store/.bg-queue/*`, `.bg-worker.lease`, `structure_funnel.jsonl`, `trends.db` (`bg_job_receipts`, `bash_coverage`) | `publish_job` in every fast hook, the worker | `drain_queue`, `coverage_report` | Every fast hook that defers work, detached worker | [background-queue.md](background-queue.md), `test_state_machine_background_queue.py` |
| 29 | `baselines` | `_measure/install_baseline.py`, `_measure/structural_ledger.py`, `_measure/baseline_provenance.py` | `baseline_state.json`, `structural_baseline.json`, `structural_trims.jsonl`, `prefix_history.jsonl`, `transcript-index.db`, and the rest in its map | Baseline capture, trim ledger, stream index | Savings, dashboard, audit offer | `SessionStart`, `SessionEnd`, CLI audit | [baselines.md](baselines.md), `test_state_machine_baselines.py` |
| 30 | `cache-cohorts` | `cache_ttl_cohorts.py`, `cache_ttl_launch.py`, `detectors/cache_instability.py` | `state.json`, `launches.json`, `cache_health.json`, `subagent_cache_state.json`, and the rest in its map | Cohort assignment, launch receipts, cache scan | Cohort decision, savings | `SessionStart`, `SessionEnd`, launcher | [cache-cohorts.md](cache-cohorts.md), `test_state_machine_cache_cohorts.py` |
| 31 | `dashboard-daemon` | `_measure/daemon.py`, `_measure/dashboard.py`, `_measure/dashboard_restart.py`, `_measure/cli.py` | `.daemon-install-failed`, `.dashboard-restart-state.json`, `dashboard-restarts.jsonl`, and the rest in its map | Daemon setup, page builds, `daemon-consent` | Daemon, `ensure-health`, dashboard | `SessionStart` (`ensure-health`), `SessionEnd`, CLI | [dashboard-daemon.md](dashboard-daemon.md), `test_state_machine_dashboard_daemon.py` |
| 32 | `fleet` | `skills/fleet-auditor/scripts/fleet.py`, `shared.py` | `fleet.db` (`fleet_runs`, `fleet_daily`, `fleet_waste`, `fleet_meta`) | `fleet scan`, `fleet audit` | `fleet report`, dashboard | None (CLI only) | [fleet.md](fleet.md), `test_state_machine_fleet.py` |
| 33 | `mcp-brakes` | `detectors/cache_instability.py`, `_measure/mcp_archive_tripwire.py` | `mcp_stability_state.json`, `cache_instability_mcp_state.json`, `mcp-live.sqlite3`, `trends.db` (`mcp_archive_*`) | Stability detector, archive brake | `refetch-guard`, archive decision | `PostToolUse:mcp__.*`, `SessionEnd` | [mcp-brakes.md](mcp-brakes.md), `test_state_machine_mcp_brakes.py` |
| 34 | `postcompact` | `postcompact_note.py`, `postcompact_reread*.py`, `postcompact_restore.py`, `postcompact_savings.py` | `postcompact-reread/`, `postcompact-note/`, `postcompact-restore/`, `trends.db` (`postcompact_*_receipts`) | Note, reread and restore ledgers | The next prompt, savings | `PreCompact`, `SessionStart` (`compact`), `UserPromptSubmit`, `PreToolUse:Read` | [postcompact.md](postcompact.md), `test_state_machine_postcompact.py` |
| 35 | `savings-ledger` | `_measure/lever_materialize.py`, `_measure/savings.py`, `nudge_followthrough.py` | `trends.db` (`savings_events`, `compression_events`, `counted_*`, `lever_*`), `headline_history.json`, and the rest in its map | Every lever, day close, corrections | Dashboard, reports, status bar | `SessionEnd` flush, background worker, CLI | [savings-ledger.md](savings-ledger.md), `test_state_machine_savings_ledger.py` |
| 36 | `savings-levers` | `_measure/tool_loading.py`, `_measure/listing_trim.py`, `_measure/skill_bodies.py`, `skill_listing_policy.py`, `_measure/routing_default.py` | `tool-loading.json`, `listing-trim.json`, `skill-bodies.json`, `skill-listing-policy/*`, and the rest in its map | Daily policy refresh, desktop tool hooks | Desktop tool, savings | `SessionStart`, `SessionEnd`, desktop tool hooks | [savings-levers.md](savings-levers.md), `test_state_machine_savings_levers.py` |
| 37 | `trials` | `holdout.py`, `_measure/pilot_report.py`, `_measure/lean_resume_receivers.py`, `_measure/first_read_revive.py`, `_measure/trends.py` | Trial database (`jobs`, `paused`, `requests`), `<job>.running`, `<job>.partial`, `periphery_exposures.jsonl`, `first_read_pending.jsonl`, `.cohort_tripwire.lock` | `pilot-report --run/--finish/--restore`, trial dispatcher | Trial dispatcher, `pilot-report --pairs` | Every tool hook inside a trial, `SessionEnd` | [trials.md](trials.md), `test_state_machine_trials.py` |
| 38 | `opencode` | `opencode/src/storage/session-store.ts`, `opencode/src/util/migrate.ts` | `sessions/<project>/<sid>.db`, `trends.db`, `.migrated-from-project-dir`, `.migrate.lock` | OpenCode plugin hooks, one-time migration | Quality score, restore, trends | OpenCode message, tool, compaction and idle hooks | [opencode.md](opencode.md), `opencode/src/util/env.datadir.test.ts` |
| 39 | `openclaw` | `openclaw/src/telemetry.ts`, `savings.ts`, `read-cache.ts`, `v5-features.ts` | `compression-events.jsonl`, `savings-events.jsonl`, `session-history.json`, `baseline-state.json` | OpenClaw plugin hooks, startup prune | Savings, dashboard, continuity | OpenClaw tool, compaction and startup hooks | [openclaw.md](openclaw.md), `openclaw/src/telemetry-prune.test.cjs` |

## 2. Cross-Machine Dependency Map

```mermaid
flowchart LR
    IP["install-pointer"] --> CG["consent-gate"]
    IP --> CC["config-cache"]
    IP --> SW["settings-write"]
    CG --> CCG["cold-compile-gate"]
    CC --> CG
    CC --> KW["keepwarm"]
    CC --> CLG["cold-guard"]
    CC --> RC["read-cache"]

    LL["lease-lock"] --> SW
    LL --> CC
    LL --> TA["tool-archive"]
    LL --> QC["quality-cache"]
    LL --> CLG
    LL --> KW
    LL --> BC["bridge-cursor"]

    SS["session-store"] --> CR["context-reset"]
    SS --> RC
    SS --> TG["thrash-guard"]
    CR --> RC
    CR --> RG["refetch-guard"]
    TA --> RG
    TA --> SS

    QC --> CP["checkpoint"]
    SS --> CP
    CLG --> CP
    CLG --> TC["trends-cursors"]
    CP --> SEF["session-end-flush"]
    KW --> SEF
    SEF --> RW["report-work"]
    RW --> TC
    SEF --> TC
    TC --> NA["next-actions"]
    RC --> TC
    TA --> TC
    CM["codemap-index"] --> RC
    CM --> TC

    CCG --> HW["hook-worker"]
    IP --> BX["bridge-codex"]
    IP --> BC
    IP --> BA["bridge-antigravity"]
    IP --> BO["bridge-other-hosts"]
    BX --> CP
    BC --> CP
    BC --> TG
    BC --> TC
    BA --> TC
    BO --> TC

    SEF --> BQ["background-queue"]
    BQ --> SL["savings-ledger"]
    BL["baselines"] --> SL
    LV["savings-levers"] --> SL
    CO["cache-cohorts"] --> SL
    PC["postcompact"] --> SL
    AG["advice-guards"] --> SL
    TR["trials"] --> SL
    SL --> TC
    SL --> DD["dashboard-daemon"]
    CR --> PC
    TA --> MB["mcp-brakes"]
    MB --> RG
    TR --> RC
    OC["opencode"]
    OW["openclaw"]
    FL["fleet"]
```

`opencode`, `openclaw` and `fleet` keep their own stores and share none with the rest.

## 3. Shared Cross-Cutting Contracts

1. **Fail-open on hot hooks, fail-closed on safety gates**: PreToolUse/PostToolUse/Stop hooks exit 0 on storage errors rather than wedging the host. Safety gates (keepwarm tripwire on corrupt sidecar, Antigravity/Cursor rollup throttle on write failure, settings key-loss guard, hook provenance deletion gate) fail closed.
2. **Redaction before persistence**: Every user/tool payload written to `tool-archive`, `session-store`, `checkpoints`, `thrash-guard`, and `bridge-cursor` passes through `credential_patterns.redact_credentials` before hitting disk.
3. **Uninstall preservation**: `measure.py cleanup --confirm` removes daemons, host hook entries, stale manifest keys, and derived `connector-records-v1.db`. User session data (`trends.db`, `checkpoints/`, `quality-cache`, `session-store/`, `tool-archive/`) is preserved by design until explicit purge.
4. **Defects register**: See [DEFECTS.md](DEFECTS.md) for every resolved defect, each with its regression test.
