"""Definition-only providers for the measure compatibility facade."""

# Shared by the facade and the bounded hook warmer. No filesystem discovery.
DOMAIN_MODULES = (
    'runtime', 'pricing', 'audit', 'dashboard', 'lifecycle', 'sessions',
    'trends', 'cache_policy', 'daemon', 'quality_archive', 'continuity',
    'savings', 'cli',
)
# Hook runners opt into first-use loading. Module-level facade code can
# only reference eager domains until the bindings have been installed.
DEFERRED_MODULES = ('audit', 'dashboard', 'sessions', 'savings', 'cli')
RUNTIME_SOURCES = ('__init__.py', '_compat.py') + tuple(name + '.py' for name in DOMAIN_MODULES) + ('dashboard_history.py', 'page_at_once.py', 'dashboard_publish.py', 'weekly_activity.py', 'headline.py', 'counted_position.py', 'counted_pricing_v5.py', 'transcript_backfill.py', 'counted_subagents.py', 'lean_resume_threshold.py', 'output_reread.py', 'session_effect.py', 'structural_ledger.py', 'structural_archives.py', 'structural_listing.py', 'structural_report.py', 'structural_seed.py', 'structural_value.py', 'rework_metrics.py', 'session_best.py', 'savings_story.py', 'savings_headline.py', 'counted_orphans.py', 'counted_cap.py', 'archive_void_evidence.py', 'cost_per_message_trend.py', 'lean_resume_receivers.py', 'routing_period.py', 'fixture_context.py', 'transcript_product.py', 'periphery_exposure.py', 'structure_funnel.py', 'setup_attachment_counter.py', 'first_read_outcomes.py', 'setup_budget_monitor.py', 'setup_connector_ledger.py', 'first_call_context.py', 'timestamp_cache.py', 'token_type_split.py', 'evidence_parallel.py', 'ttl_period.py', 'first_read_revive.py', 'mcp_archive_tripwire.py', 'compaction_survival.py', 'archive_void_codex.py', 'compression_fixture_void.py', 'feature_health.py', 'archive_health.py', 'coverage_report.py', 'file_refetch.py', 'holdout_report.py', 'structural_dedupe.py', 'setup_step.py', 'baseline_provenance.py', 'like_for_like.py', 'model_families.py', 'own_price_card.py', 'transcript_stream.py', 'checkpoint_direction.py', 'checkpoint_retention.py')
RUNTIME_SOURCES += ('keepwarm_safety.py', 'keepwarm_economics.py', 'keepwarm_budget.py', 'keepwarm_linux.py', 'mod_action_booking.py', 'mod_action_diagnostics.py', 'mod_action_selftest.py', 'install_baseline.py', 'routing_credit.py', 'mod_compaction_booking.py', 'mod_fresh_booking.py', 'quality_continuity.py', 'quality_checkpoint.py', 'quality_resume.py', 'codex_quality.py', 'lease_candidate_cleanup.py', 'session_store_spool.py', 'upgrade_drain_control.py', 'compression_scan_checkpoint.py', 'status_bar_lock.py', 'session_flush_lock.py', 'context_reset_marker.py', 'holdout_fallback.py', 'dashboard_heal_claim.py', 'selfheal_guard.py', 'config_cache.py', 'setup_observation_cache.py', 'status_bar_refresh.py', 'routing_default.py', 'pilot_report.py',)
RUNTIME_SOURCES += ('report_work.py', 'nudge_followthrough.py', 'runway_all_in.py',)
RUNTIME_SOURCES += ('session_activity.py', 'routing_savings.py', 'pt_resume_cues.py', 'subscription_audits.py', 'limit_units.py', 'local_adapt.py', 'prefix_cost.py', 'poc_commands.py', 'counted_closes.py', 'counted_headline.py', 'apply_safe.py', 'autocompact_advice.py', 'earlier_compaction.py', 'cold_guard.py', 'keepwarm_auto.py', 'keepwarm_rearm.py', 'next_actions.py', 'change_list.py', 'ttl_file_memo.py', 'project_md_walk.py', 'capacity_gain.py', 'install_spend.py', 'consent_inherited.py', 'run_memo.py', 'connector_cache.py', 'dated_cards.py', 'counted_foreign.py', 'counted_markers.py', 'refetch_credit.py', 'same_era.py', 'history_migration.py', 'history_rebuild.py', 'cleanup_targets.py', 'schema_cost.py', 'session_cleanup.py', 'usage_coverage.py', 'usage_evidence.py', 'lever_savings.py', 'lever_materialize.py', 'shared_prefix_savings.py', 'suggestion_savings.py', 'skill_listing_savings.py', 'skill_bodies.py', 'dashboard_restart.py', 'booked_correction.py', 'tool_loading.py', 'listing_trim.py', 'instruction_reach.py', 'trim_truth.py', 'carry_netting.py', 'booked_rows.py', 'archive_proof.py', 'own_note_price.py', 'price_catchup.py', 'setup_writes.py', 'setup_subagents.py',)
# Consumed by the next facade initialization in the hook process.
HOOK_IMPORT = False


def install_hook_lookups(namespace, providers):
    """Load facade-only imports and deferred definitions at first use."""
    import importlib
    import sys

    # These names are used only via facade attributes in the split providers.
    # Keep normal imports eager for library callers that patch the facade.
    modules = {name: name for name in (
        'antigravity_session', 'copilot_session', 'cursor_session', 'hermes_session',
        'codex_state', 'codex_io', 'codex_session', 'checkpoint_state', 'glob',
        'deterministic_candidates', 'platform', 'textwrap', 'unicodedata',
        'bisect', 'heapq', 'hmac', 'secrets', 'tempfile', 'shutil',
    )}
    modules.update(_structural_report='_measure.structural_report',
                   _counted_pricing_v5='_measure.counted_pricing_v5',
                   _counted_subagents='_measure.counted_subagents',
                   _headline='_measure.headline',
                   _output_reread='_measure.output_reread',
                   _transcript_product='_measure.transcript_product',
                   _transcript_backfill='_measure.transcript_backfill',
                   tomllib='tomllib' if sys.version_info >= (3, 11) else '_measure._vendor.tomli')
    for key in modules:
        namespace.pop(key, None)  # a reload after an eager initialization

    def __getattr__(name):
        if name in modules:
            return namespace.setdefault(name, importlib.import_module(modules[name]))
        binding = providers.pending.get(name)
        if binding is not None:
            providers.load(binding.domain)
            if name in namespace:
                return namespace[name]
        error = AttributeError(f"module {namespace.get('__name__')!r} has no attribute {name!r}"); error.name = name; raise error  # name= is 3.10+

    def __dir__():
        return sorted(set(namespace) | set(providers.pending) | set(modules))
    __getattr__._measure_lazy = __dir__._measure_lazy = True
    namespace['__getattr__'], namespace['__dir__'] = __getattr__, __dir__
