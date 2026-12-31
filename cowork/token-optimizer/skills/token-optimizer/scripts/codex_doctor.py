#!/usr/bin/env python3
"""Codex-specific install readiness checks for Token Optimizer."""

from __future__ import annotations

import argparse
import json
import os
import re
from pathlib import Path
from typing import Any

from runtime_env import codex_home, detect_runtime, runtime_home
import codex_compact_prompt
import codex_install
import codex_state
import codex_statusline
from hook_provenance import echo_command

SUPPORTED_HOOK_EVENTS = {
    "PreToolUse",
    "PermissionRequest",
    "PostToolUse",
    "SessionStart",
    "UserPromptSubmit",
    "Stop",
    "SubagentStart",
    "SubagentStop",
}
BASH_ONLY_EVENTS = {"PreToolUse", "PermissionRequest", "PostToolUse"}
REQUIRED_FILES = (
    ".codex-plugin/plugin.json",
    "hooks/python-launcher.sh",
    "hooks/run.py",
    "hooks/fast_dispatch.py",
    "hooks/precompact_runner.py",
    "skills/token-optimizer/scripts/codex_hook_bridge.py",
    "skills/token-optimizer/scripts/codex_session.py",
    "skills/token-optimizer/scripts/codex_compact_prompt.py",
    "skills/token-optimizer/scripts/codex_statusline.py",
    "skills/token-optimizer/scripts/codex_install.py",
    "skills/token-optimizer/scripts/bash_hook.py",
    "skills/token-optimizer/scripts/bash_compress.py",
    "skills/token-optimizer/scripts/context_intel.py",
    "skills/token-optimizer/scripts/archive_result.py",
    "skills/token-optimizer/scripts/archive_retention.py",
    "skills/token-optimizer/scripts/archive_verify.py",
    "skills/token-optimizer/scripts/visibility_rule.py",
    "skills/token-optimizer/scripts/measure.py",
    "skills/token-optimizer/scripts/session_store.py",
    "skills/token-optimizer/scripts/session_store_guard.py",
    "skills/token-optimizer/scripts/outline.py",
    "skills/token-optimizer/scripts/runtime_env.py",
    # Imported at load time by a file above (tests/test_payload_load_time_imports.py).
    "skills/token-optimizer/scripts/antigravity_session.py",
    "skills/token-optimizer/scripts/bash_whitelist.py",
    "skills/token-optimizer/scripts/checkpoint_state.py",
    "skills/token-optimizer/scripts/codex_hook_provenance.py",
    "skills/token-optimizer/scripts/codex_io.py",
    "skills/token-optimizer/scripts/codex_state.py",
    "skills/token-optimizer/scripts/copilot_session.py",
    "skills/token-optimizer/scripts/credential_patterns.py",
    "skills/token-optimizer/scripts/credential_url_patterns.py",
    "skills/token-optimizer/scripts/cursor_session.py",
    "skills/token-optimizer/scripts/deterministic_candidates.py",
    "skills/token-optimizer/scripts/hermes_session.py",
    "skills/token-optimizer/scripts/hint_paths.py",
    "skills/token-optimizer/scripts/hook_io.py",
    "skills/token-optimizer/scripts/hook_config_cache.py",
    "skills/token-optimizer/scripts/hook_dynamic_compact.py",
    "skills/token-optimizer/scripts/install_pointer.py",
    "skills/token-optimizer/scripts/hook_state_markers.py",
    "skills/token-optimizer/scripts/hook_bg_queue.py",
    "skills/token-optimizer/scripts/hook_fast_reset.py",
    "skills/token-optimizer/scripts/hook_read_fast.py",
    "skills/token-optimizer/scripts/hook_posttool_fast.py",
    "skills/token-optimizer/scripts/hook_context.py",
    "skills/token-optimizer/scripts/hook_continuity.py",
    "skills/token-optimizer/scripts/hook_lifecycle.py",
    "skills/token-optimizer/scripts/hook_lifecycle_fast.py",
    "skills/token-optimizer/scripts/hook_quality.py",
    "skills/token-optimizer/scripts/hook_quality_fast.py",
    "skills/token-optimizer/scripts/hook_quality_score.py",
    "skills/token-optimizer/scripts/hook_checkpoint_fast.py",
    "skills/token-optimizer/scripts/hook_provenance.py",
    "skills/token-optimizer/scripts/shipped_hook_templates.py",
    "skills/token-optimizer/scripts/hook_runtime.py",
    "skills/token-optimizer/scripts/session_end.py",
    "skills/token-optimizer/scripts/path_privacy.py",
    "skills/token-optimizer/scripts/plugin_env.py",
    "skills/token-optimizer/scripts/process_identity.py",
    "skills/token-optimizer/scripts/recovery_output.py",
    "skills/token-optimizer/scripts/refetch_fingerprint.py",
    "skills/token-optimizer/scripts/config_mutation.py",
    "skills/token-optimizer/scripts/feature_switch.py",
    "skills/token-optimizer/scripts/token_estimate.py",
    "skills/token-optimizer/scripts/context_delivery.py",
    "skills/token-optimizer/scripts/routing_worker.py",
    "skills/token-optimizer/scripts/reset_epoch.py",
    "skills/token-optimizer/scripts/session_activity.py",
    "skills/token-optimizer/scripts/spawn_utils.py",
    "skills/token-optimizer/scripts/structure_map.py",
    "skills/token-optimizer/scripts/js_ts_strip.py",
    "skills/token-optimizer/scripts/utf8_io.py",
)

SKILL_INSTALL_FILES = (
    "SKILL.md",
    "scripts/codex_hook_bridge.py",
    "scripts/codex_session.py",
    "scripts/codex_compact_prompt.py",
    "scripts/codex_statusline.py",
    "scripts/codex_install.py",
    "scripts/measure.py",
    "scripts/visibility_rule.py",
    "scripts/session_store.py",
    "scripts/session_store_guard.py",
    "scripts/runtime_env.py",
    # Imported at load time by a file above (tests/test_payload_load_time_imports.py).
    "scripts/archive_verify.py",
    "scripts/antigravity_session.py",
    "scripts/checkpoint_state.py",
    "scripts/codex_hook_provenance.py",
    "scripts/codex_io.py",
    "scripts/codex_state.py",
    "scripts/copilot_session.py",
    "scripts/credential_patterns.py",
    "scripts/credential_url_patterns.py",
    "scripts/cursor_session.py",
    "scripts/deterministic_candidates.py",
    "scripts/hermes_session.py",
    "scripts/hint_paths.py",
    "scripts/hook_io.py",
    "scripts/hook_config_cache.py",
    "scripts/hook_dynamic_compact.py",
    "scripts/install_pointer.py",
    "scripts/hook_state_markers.py",
    "scripts/hook_bg_queue.py",
    "scripts/hook_fast_reset.py",
    "scripts/hook_read_fast.py",
    "scripts/hook_posttool_fast.py",
    "scripts/hook_context.py",
    "scripts/hook_continuity.py",
    "scripts/hook_lifecycle.py",
    "scripts/hook_lifecycle_fast.py",
    "scripts/hook_quality.py",
    "scripts/hook_quality_fast.py",
    "scripts/hook_quality_score.py",
    "scripts/hook_checkpoint_fast.py",
    "scripts/hook_provenance.py",
    "scripts/shipped_hook_templates.py",
    "scripts/hook_runtime.py",
    "scripts/session_end.py",
    "scripts/path_privacy.py",
    "scripts/plugin_env.py",
    "scripts/process_identity.py",
    "scripts/config_mutation.py",
    "scripts/feature_switch.py",
    "scripts/token_estimate.py",
    "scripts/context_delivery.py",
    "scripts/routing_worker.py",
    "scripts/reset_epoch.py",
    "scripts/session_activity.py",
    "scripts/spawn_utils.py",
    "scripts/utf8_io.py",
)


# Completeness is separate from the legacy healthy-output counts.
_MEASURE_PACKAGE_FILES = ('_measure/__init__.py', '_measure/_compat.py', '_measure/runtime.py', '_measure/pricing.py', '_measure/audit.py', '_measure/dashboard.py', '_measure/lifecycle.py', '_measure/sessions.py', '_measure/trends.py', '_measure/cache_policy.py', '_measure/daemon.py', '_measure/quality_archive.py', '_measure/continuity.py', '_measure/savings.py', '_measure/cli.py', '_measure/dashboard_history.py', '_measure/page_at_once.py', '_measure/dashboard_publish.py', '_measure/weekly_activity.py', '_measure/headline.py', '_measure/counted_position.py', '_measure/counted_pricing_v5.py', '_measure/transcript_backfill.py', '_measure/counted_subagents.py', '_measure/lean_resume_threshold.py', '_measure/output_reread.py', '_measure/session_effect.py', '_measure/structural_ledger.py', '_measure/structural_archives.py', '_measure/structural_listing.py', '_measure/structural_report.py', '_measure/structural_seed.py', '_measure/structural_value.py', '_measure/rework_metrics.py', '_measure/session_best.py', '_measure/savings_story.py', '_measure/savings_headline.py', '_measure/counted_orphans.py', '_measure/counted_cap.py', '_measure/archive_void_evidence.py', '_measure/cost_per_message_trend.py', '_measure/lean_resume_receivers.py', '_measure/routing_period.py', '_measure/fixture_context.py', '_measure/transcript_product.py', '_measure/periphery_exposure.py', '_measure/structure_funnel.py', '_measure/setup_attachment_counter.py', '_measure/first_read_outcomes.py', '_measure/setup_budget_monitor.py', '_measure/setup_connector_ledger.py', '_measure/first_call_context.py', '_measure/timestamp_cache.py', '_measure/token_type_split.py', '_measure/evidence_parallel.py', '_measure/ttl_period.py', '_measure/first_read_revive.py', '_measure/mcp_archive_tripwire.py', '_measure/compaction_survival.py', '_measure/archive_void_codex.py', '_measure/compression_fixture_void.py', '_measure/feature_health.py', '_measure/archive_health.py', '_measure/coverage_report.py', '_measure/file_refetch.py', '_measure/holdout_report.py', '_measure/structural_dedupe.py', '_measure/setup_step.py', '_measure/baseline_provenance.py', '_measure/like_for_like.py', '_measure/model_families.py', '_measure/own_price_card.py', '_measure/transcript_stream.py', '_measure/checkpoint_direction.py', '_measure/checkpoint_retention.py', '_measure/keepwarm_safety.py', '_measure/keepwarm_economics.py', '_measure/keepwarm_budget.py', '_measure/keepwarm_linux.py', '_measure/mod_action_booking.py', '_measure/mod_action_diagnostics.py', '_measure/mod_action_selftest.py', '_measure/install_baseline.py', '_measure/routing_credit.py', '_measure/mod_compaction_booking.py', '_measure/mod_fresh_booking.py', '_measure/quality_continuity.py', '_measure/quality_checkpoint.py', '_measure/quality_resume.py', '_measure/codex_quality.py', '_measure/lease_candidate_cleanup.py', '_measure/session_store_spool.py', '_measure/upgrade_drain_control.py', '_measure/compression_scan_checkpoint.py', '_measure/status_bar_lock.py', '_measure/session_flush_lock.py', '_measure/context_reset_marker.py', '_measure/holdout_fallback.py', '_measure/dashboard_heal_claim.py', '_measure/selfheal_guard.py', '_measure/config_cache.py', '_measure/setup_observation_cache.py', '_measure/status_bar_refresh.py', '_measure/routing_default.py', '_measure/pilot_report.py', '_measure/report_work.py', '_measure/nudge_followthrough.py', '_measure/runway_all_in.py', '_measure/session_activity.py', '_measure/routing_savings.py', '_measure/pt_resume_cues.py', '_measure/subscription_audits.py', '_measure/limit_units.py', '_measure/local_adapt.py', '_measure/prefix_cost.py', '_measure/poc_commands.py', '_measure/counted_closes.py', '_measure/counted_headline.py', '_measure/apply_safe.py', '_measure/autocompact_advice.py', '_measure/earlier_compaction.py', '_measure/cold_guard.py', '_measure/keepwarm_auto.py', '_measure/keepwarm_rearm.py', '_measure/next_actions.py', '_measure/change_list.py', '_measure/ttl_file_memo.py', '_measure/project_md_walk.py', '_measure/capacity_gain.py', '_measure/install_spend.py', '_measure/consent_inherited.py', '_measure/run_memo.py', '_measure/connector_cache.py', '_measure/dated_cards.py', '_measure/counted_foreign.py', '_measure/counted_markers.py', '_measure/refetch_credit.py', '_measure/same_era.py', '_measure/history_migration.py', '_measure/history_rebuild.py', '_measure/cleanup_targets.py', '_measure/schema_cost.py', '_measure/session_cleanup.py', '_measure/usage_coverage.py', '_measure/usage_evidence.py', '_measure/lever_savings.py', '_measure/lever_materialize.py', '_measure/shared_prefix_savings.py', '_measure/suggestion_savings.py', '_measure/skill_listing_savings.py', '_measure/skill_bodies.py', '_measure/dashboard_restart.py', '_measure/booked_correction.py', '_measure/tool_loading.py', '_measure/listing_trim.py', '_measure/instruction_reach.py', '_measure/trim_truth.py', '_measure/carry_netting.py', '_measure/booked_rows.py', '_measure/archive_proof.py', '_measure/own_note_price.py', '_measure/price_catchup.py', '_measure/setup_writes.py', '_measure/setup_subagents.py')


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


def _skill_root() -> Path:
    return Path(__file__).resolve().parents[1]


def _is_plugin_repo(root: Path) -> bool:
    return (root / ".codex-plugin" / "plugin.json").exists()


def _check(status: str, name: str, detail: str) -> dict[str, str]:
    return {"status": status, "name": name, "detail": detail}


def _load_json(path: Path) -> tuple[Any | None, str | None]:
    try:
        return json.loads(path.read_text(encoding="utf-8")), None
    except (OSError, ValueError) as exc:
        return None, str(exc)


def _codex_home_warnings() -> list[dict[str, str]]:
    checks: list[dict[str, str]] = []
    home = codex_home()
    raw = os.environ.get("CODEX_HOME", "").strip()

    if raw:
        requested = Path(raw).expanduser()
        try:
            requested_resolved = requested.resolve(strict=False)
        except (OSError, ValueError):
            requested_resolved = requested
        if requested_resolved != home.resolve(strict=False):
            checks.append(_check("FAIL", "CODEX_HOME", f"ignored unsafe CODEX_HOME={raw!r}; using {home}"))
        else:
            checks.append(_check("OK", "CODEX_HOME", str(home)))
    else:
        checks.append(_check("OK", "CODEX_HOME", f"default {home}"))

    if home.exists():
        checks.append(_check("OK", "Codex home exists", str(home)))
    else:
        checks.append(_check("WARN", "Codex home exists", f"{home} does not exist yet"))

    parent = home if home.exists() else home.parent
    if os.access(parent, os.W_OK):
        checks.append(_check("OK", "Codex storage writable", str(parent)))
    else:
        checks.append(_check("FAIL", "Codex storage writable", f"{parent} is not writable"))

    return checks


def _manifest_checks(root: Path) -> list[dict[str, str]]:
    path = root / ".codex-plugin" / "plugin.json"
    data, error = _load_json(path)
    if error:
        return [_check("FAIL", "Plugin manifest", error)]
    if not isinstance(data, dict):
        return [_check("FAIL", "Plugin manifest", "manifest is not a JSON object")]

    checks = []
    name = data.get("name")
    version = data.get("version")
    if name == "token-optimizer":
        checks.append(_check("OK", "Plugin name", name))
    else:
        checks.append(_check("FAIL", "Plugin name", f"expected token-optimizer, got {name!r}"))
    if isinstance(version, str) and version.strip():
        checks.append(_check("OK", "Plugin version", version))
    else:
        checks.append(_check("FAIL", "Plugin version", "missing or blank version"))
    return checks


def _hook_config_checks(root: Path) -> list[dict[str, str]]:
    path = root / ".codex" / "hooks.json"
    data, error = _load_json(path)
    if error:
        return [_check("FAIL", "Codex hooks", error)]
    if not isinstance(data, dict) or not isinstance(data.get("hooks"), dict):
        return [_check("FAIL", "Codex hooks", "expected top-level hooks object")]

    checks = []
    hooks = data["hooks"]
    unsupported = sorted(set(hooks) - SUPPORTED_HOOK_EVENTS)
    if unsupported:
        checks.append(_check("FAIL", "Hook events", f"unsupported events: {', '.join(unsupported)}"))
    else:
        checks.append(_check("OK", "Hook events", ", ".join(sorted(hooks))))

    for event_name, groups in hooks.items():
        if not isinstance(groups, list):
            checks.append(_check("FAIL", f"{event_name} groups", "expected list"))
            continue
        for group_index, group in enumerate(groups):
            if not isinstance(group, dict):
                checks.append(_check("FAIL", f"{event_name}[{group_index}]", "expected object"))
                continue
            matcher = group.get("matcher")
            if event_name in BASH_ONLY_EVENTS and matcher not in (None, "", "Bash", "^Bash$"):
                checks.append(
                    _check("FAIL", f"{event_name} matcher", f"Codex currently supports Bash hook payloads, got {matcher!r}")
                )
            for hook_index, hook in enumerate(group.get("hooks", [])):
                if not isinstance(hook, dict):
                    checks.append(_check("FAIL", f"{event_name} hook", "expected object"))
                    continue
                if hook.get("type") != "command":
                    checks.append(_check("FAIL", f"{event_name} hook", f"unsupported type {hook.get('type')!r}"))
                if hook.get("async"):
                    checks.append(_check("FAIL", f"{event_name} hook", "async hooks are skipped by current Codex"))
                timeout = hook.get("timeout")
                if isinstance(timeout, (int, float)) and timeout > 300:
                    checks.append(_check("WARN", f"{event_name} hook timeout", f"timeout={timeout} may be in milliseconds (Codex expects seconds)"))
                command = hook.get("command", "")
                if not isinstance(command, str) or not command.strip():
                    checks.append(_check("FAIL", f"{event_name} hook", "missing command"))
                elif _command_mentions_missing_path(root, command):
                    checks.append(_check("FAIL", f"{event_name} hook {hook_index}", f"missing file in command: {command}"))

    if not any(c["status"] == "FAIL" and c["name"].startswith("Hook") for c in checks):
        checks.append(_check("OK", "Hook commands", "all referenced repo files exist"))
    return checks


def _command_mentions_missing_path(root: Path, command: str) -> bool:
    # Absolute paths (e.g. a stale version-pinned marketplace install path whose
    # version dir was deleted on upgrade) must be checked as-is, NOT re-rooted
    # under the doctor's own repo root — re-rooting always "finds" the trailing
    # hooks/... tail and masks the real missing path. Capture the FULL
    # absolute path (including the /.../<version>/ prefix), not just the tail.
    for match in re.findall(r"/[A-Za-z0-9_./-]+/(?:hooks|skills)/[A-Za-z0-9_./-]+", command):
        if not Path(match).exists():
            return True
    # Relative paths (dev/install.sh installs use legitimate relative paths and
    # must not become false positives) are re-rooted under root as before.
    for match in re.findall(r"(?:(?:\\.|/)?(?:hooks|skills)/[A-Za-z0-9_./-]+)", command):
        if match.startswith("/"):
            continue  # already handled by the absolute-path pass above
        candidate = root / match.lstrip("./")
        if not candidate.exists():
            return True
    return False


def _required_file_checks(root: Path) -> list[dict[str, str]]:
    missing = [rel for rel in REQUIRED_FILES if not (root / rel).exists()]
    missing += ['skills/token-optimizer/scripts/' + rel for rel in _MEASURE_PACKAGE_FILES
                if not (root / 'skills/token-optimizer/scripts' / rel).is_file()]
    if missing:
        return [_check("FAIL", "Required files", ", ".join(missing))]
    return [_check("OK", "Required files", f"{len(REQUIRED_FILES)} present")]


def _skill_install_checks() -> list[dict[str, str]]:
    root = _skill_root()
    missing = [rel for rel in SKILL_INSTALL_FILES if not (root / rel).exists()]
    missing += ['scripts/' + rel for rel in _MEASURE_PACKAGE_FILES
                if not (root / 'scripts' / rel).is_file()]
    if missing:
        return [_check("FAIL", "Installed skill files", ", ".join(missing))]
    return [
        _check("OK", "Install shape", f"standalone Codex skill at {root}"),
        _check("OK", "Installed skill files", f"{len(SKILL_INSTALL_FILES)} present"),
    ]


def _compact_prompt_check() -> dict[str, str]:
    config_path = codex_home() / "config.toml"
    try:
        text = config_path.read_text(encoding="utf-8")
    except OSError:
        return _check("FAIL", "Compact prompt", f"{config_path} not found; run measure.py codex-compact-prompt --install")
    except UnicodeDecodeError:
        return _check("FAIL", "Compact prompt", f"{config_path} is not valid UTF-8; run measure.py codex-compact-prompt --install")
    expected = codex_home() / "token-optimizer" / "codex-compact-prompt.md"
    state = codex_compact_prompt.configured_prompt_state(text, expected)
    if state == "ours" and expected.exists():
        return _check("OK", "Compact prompt", str(expected))
    if state == "misplaced":
        return _check("FAIL", "Compact prompt", "setting sits inside a table, so Codex ignores it; rerun measure.py codex-compact-prompt --install to move it")
    if state in ("ours", "custom"):
        return _check("WARN", "Compact prompt", "custom compact prompt configured")
    return _check("FAIL", "Compact prompt", "not configured yet; run measure.py codex-compact-prompt --install")


def _stop_hook_activity_check() -> dict[str, str]:
    """Report the last Stop-hook refresh, so "registered" and "actually ran"
    are no longer the same line (issue #276)."""
    status_path = runtime_home() / "token-optimizer" / "hook-status.json"
    data, error = _load_json(status_path)
    entry = data.get("stop_flush") if isinstance(data, dict) else None
    if error or not isinstance(entry, dict):
        return _check("WARN", "Stop hook last run", "no run recorded yet; finish one Codex turn, then run the doctor again")
    when = entry.get("at", "unknown time")
    result = str(entry.get("result", "unknown"))
    level = "WARN" if result.startswith("error") else "OK"
    detail = f"{when}: {result}"
    # What the host actually sent (field presence only, never values) and
    # whether the checkpoint could be tied to a session (issue #278).
    for key, label in (("stop_payload", "host payload"), ("stop_capture", "checkpoint")):
        extra = data.get(key) if isinstance(data, dict) else None
        if isinstance(extra, dict) and extra.get("result"):
            detail += f"; {label} ({extra.get('at', 'unknown time')}): {extra['result']}"
            if key == "stop_capture" and str(extra["result"]).startswith("skipped"):
                level = "WARN"
    return _check(level, "Stop hook last run", detail)


def _status_line_check() -> dict[str, str]:
    try:
        state = codex_statusline.status()
    except Exception:
        return _check("WARN", "Codex CLI status line", "status check failed")
    if state.startswith("configured: Token Optimizer"):
        return _check("OK", "Codex CLI status line", state)
    if state.startswith("configured: custom"):
        return _check("WARN", "Codex CLI status line", state)
    return _check("WARN", "Codex CLI status line", "not configured; rerun codex-install with --enable-status-line")


def _has_our_hooks(data: dict[str, Any], hooks_path=None) -> bool:
    """Same ownership test the installer uses. The consolidated runner hooks
    carry no "token-optimizer/scripts" text on POSIX installs, so a substring
    check called a working install "no Token Optimizer hooks"."""
    proof = codex_install._codex_proof(hooks_path)
    for event, groups in data.get("hooks", {}).items():
        if isinstance(groups, list) and any(codex_install._is_token_optimizer_group(event, g, proof)
                                            for g in groups):
            return True
    return False


# Our hook scripts as a hook names them (hooks/<script>, either separator), so a
# user's own run.py or *_runner.py elsewhere is not called one of ours.
_OUR_HOOK_SCRIPTS = tuple(sep.join(("hooks", name)) for name in (
    "run.py", "fast_dispatch.py", "module_runner.py", "precompact_runner.py",
    "posttooluse_runner.py", "sessionstart_runner.py",
    "stop_runner.py", "userpromptsubmit_runner.py") for sep in ("/", "\\"))


def _unproven_hook_checks() -> list[dict[str, str]]:
    """One line per hook that names our scripts but that Token Optimizer
    cannot prove it wrote: installs and uninstalls leave it alone."""
    hooks_path = codex_home() / "hooks.json"
    data, error = _load_json(hooks_path)
    if error or not isinstance(data, dict) or not isinstance(data.get("hooks"), dict):
        return []
    names = ("token-optimizer", "measure.py", "python-launcher.sh") + _OUR_HOOK_SCRIPTS
    proof = codex_install._codex_proof(hooks_path)
    return [_check("WARN", "Unrecognized hook", f"{echo_command(command, 120)} in {hooks_path}: not written by this "
                   "Token Optimizer install, so it was left alone; delete it there if you do not want it")
            for command in proof.unproven(data, names)]


def _global_hook_check() -> dict[str, str]:
    hooks_path = codex_home() / "hooks.json"
    data, error = _load_json(hooks_path)
    if error:
        return _check("FAIL", "Global hooks", f"{hooks_path} not found; run measure.py codex-install")
    if not isinstance(data, dict) or not isinstance(data.get("hooks"), dict):
        return _check("FAIL", "Global hooks", f"{hooks_path} has no hooks object")
    if _has_our_hooks(data, hooks_path):
        return _check("OK", "Global hooks", str(hooks_path))
    return _check("WARN", "Global hooks", f"no Token Optimizer hooks in {hooks_path}; run measure.py codex-install")


def _hook_shell_check() -> list[dict[str, str]]:
    """Flag Windows launcher hook commands only cmd.exe can run (issue #278).

    Codex runs a command hook in the session shell, normally PowerShell, which
    cannot parse the ``set ... &&`` prefix or a quoted first token that older
    installs wrote. The hook then exits 1 before Token Optimizer starts.
    """
    hooks_path = codex_home() / "hooks.json"
    data, error = _load_json(hooks_path)
    if error or not isinstance(data, dict) or not isinstance(data.get("hooks"), dict):
        return []
    ours = 0
    cmd_only = 0
    dev_only = 0
    proof = codex_install._codex_proof(hooks_path)
    advices: list[str] = []
    for event, groups in data["hooks"].items():
        if not isinstance(groups, list):
            continue
        for group in groups:
            if not isinstance(group, dict):
                continue
            group_ours = codex_install._is_token_optimizer_group(event, group, proof)
            for hook in group.get("hooks", []):
                command = hook.get("command") if isinstance(hook, dict) else None
                if not isinstance(command, str):
                    continue
                # Dev-checkout installs (non-semver root) carry no launcher
                # marker: they are `set "TOKEN_OPTIMIZER_RUNTIME=codex" && ...
                # hooks/run.py`, cmd-only by construction.
                dev_checkout = (command.startswith('set "TOKEN_OPTIMIZER_RUNTIME=codex" && ')
                                and re.search(r"hooks[/\\]+run\.py", command) is not None
                                and codex_install._LAUNCHER_MARKER not in command)
                if not dev_checkout and not (group_ours and codex_install._LAUNCHER_MARKER in command):
                    continue
                ours += 1
                if dev_checkout:
                    dev_only += 1
                    continue
                if not codex_install.is_shell_neutral_command(command):
                    cmd_only += 1
                    advice = codex_install.explain_cmd_only_command(command)
                    if advice and advice not in advices:
                        advices.append(advice)
    if not ours:
        return []
    if dev_only and not cmd_only:
        return [_check(
            "WARN", "Hook shell compatibility",
            f"{dev_only} of {ours} hook command(s) come from a development checkout and only run under cmd.exe; "
            "Codex normally runs hooks in PowerShell, where they exit 1. To fix: run measure.py codex-install "
            "again from the checkout (it now writes a form PowerShell runs), then restart Codex")]
    if dev_only or cmd_only:
        cmd_only += dev_only
    if cmd_only:
        # Say exactly what to change when the cause is known (an interpreter or
        # plugin folder no PowerShell-safe spelling exists for), else the
        # generic repair (issue #278).
        fix = "; ".join(advices) if advices else (
            "run any measure.py command to repair them or rerun measure.py codex-install, "
            "then restart Codex")
        return [_check(
            "WARN", "Hook shell compatibility",
            f"{cmd_only} of {ours} hook command(s) only run under cmd.exe, but Codex normally runs hooks in "
            f"PowerShell, where they exit 1 before Token Optimizer starts. To fix: {fix}")]
    return [_check("OK", "Hook shell compatibility", f"{ours} hook command(s) run under PowerShell and cmd.exe")]


def _global_hook_config_checks() -> list[dict[str, str]]:
    hooks_path = codex_home() / "hooks.json"
    data, error = _load_json(hooks_path)
    if error:
        return []
    if not isinstance(data, dict) or not isinstance(data.get("hooks"), dict):
        return []
    return _validate_hook_structure(data, hooks_path)


def _validate_hook_structure(data: dict[str, Any], source_path: Path) -> list[dict[str, str]]:
    checks: list[dict[str, str]] = []
    hooks = data["hooks"]
    unsupported = sorted(set(hooks) - SUPPORTED_HOOK_EVENTS)
    if unsupported:
        checks.append(_check("FAIL", f"Hook events ({source_path.name})", f"unsupported events: {', '.join(unsupported)}"))

    for event_name, groups in hooks.items():
        if not isinstance(groups, list):
            continue
        for group_index, group in enumerate(groups):
            if not isinstance(group, dict):
                continue
            for hook in group.get("hooks", []):
                if not isinstance(hook, dict):
                    continue
                if hook.get("async"):
                    checks.append(_check("FAIL", f"{event_name} hook", "async hooks are skipped by current Codex"))
                timeout = hook.get("timeout")
                if isinstance(timeout, (int, float)) and timeout > 300:
                    checks.append(_check("WARN", f"{event_name} hook timeout", f"timeout={timeout} may be in milliseconds (Codex expects seconds)"))
    return checks


def _project_hook_check(project: Path) -> dict[str, str]:
    hooks_path = project / ".codex" / "hooks.json"
    data, error = _load_json(hooks_path)
    if error:
        return _check("WARN", "Project hooks", f"{hooks_path} not found; per-project hooks are optional when global hooks are installed")
    if not isinstance(data, dict) or not isinstance(data.get("hooks"), dict):
        return _check("FAIL", "Project hooks", f"{hooks_path} has no hooks object")
    if _has_our_hooks(data, hooks_path):
        return _check("OK", "Project hooks", str(hooks_path))
    return _check("WARN", "Project hooks", f"no Token Optimizer hooks installed in {hooks_path}; manual refresh mode avoids visible Codex hook rows")


def _project_feature_checks(project: Path) -> list[dict[str, str]]:
    # Features count from the global hooks file AND the project one: the
    # default install is global, so a project-only view reported every
    # feature as missing on a correctly installed machine.
    hooks: dict[str, list] = {}
    for hooks_path in (codex_home() / "hooks.json", project / ".codex" / "hooks.json"):
        data, error = _load_json(hooks_path)
        if error or not isinstance(data, dict) or not isinstance(data.get("hooks"), dict):
            continue
        for event, groups in data["hooks"].items():
            if isinstance(groups, list):
                hooks.setdefault(event, []).extend(groups)
    if not hooks:
        return []

    checks = []
    if _has_project_hook(hooks, "PreToolUse", "Bash", ("codex_command_compress.py", "bash_hook.py")):
        checks.append(_check("OK", "Feature: Bash compression", "enabled for PreToolUse(Bash)"))
    else:
        checks.append(_check("OK", "Feature: Bash compression", "off by default to avoid visible Codex PreToolUse hook spam"))

    required_features = (
        # Current installs route through the consolidated runners; the older
        # per-script names still count so a pre-runner install reads right.
        ("Session continuity and dashboard refresh", "Stop", None, ("stop_runner.py", "session-end-flush")),
    )
    optional_noisy_features = (
        ("Prompt quality nudges", "UserPromptSubmit", None, ("userpromptsubmit_runner.py", "codex_hook_bridge.py")),
        ("Subagent sprawl tracking", "SubagentStart", None, ("subagent-start",)),
        ("Tool output archive", "PostToolUse", "Bash", ("posttooluse_runner.py", "archive_result.py")),
        ("Context intelligence", "PostToolUse", "Bash", ("posttooluse_runner.py", "context_intel.py")),
    )
    for feature, event, matcher, needle in required_features:
        if _has_project_hook(hooks, event, matcher, needle):
            checks.append(_check("OK", f"Feature: {feature}", "available in current Codex adapter"))
        else:
            checks.append(_check("WARN", f"Feature: {feature}", f"manual refresh mode; install low-noise Stop hook with measure.py codex-install --project {project}"))
    for feature, event, matcher, needle in optional_noisy_features:
        if _has_project_hook(hooks, event, matcher, needle):
            checks.append(_check("OK", f"Optional feature: {feature}", "enabled; Codex Desktop will show visible hook rows"))
        else:
            checks.append(_check("OK", f"Optional feature: {feature}", "off by default to avoid visible Codex hook rows"))

    repo_root = _repo_root()
    parser_path = (
        repo_root / "skills/token-optimizer/scripts/codex_session.py"
        if _is_plugin_repo(repo_root)
        else _skill_root() / "scripts/codex_session.py"
    )
    if parser_path.exists():
        checks.append(_check("OK", "Feature: Dashboard session parsing", "available in current Codex adapter"))
    else:
        checks.append(_check("FAIL", "Feature: Dashboard session parsing", f"missing {parser_path}"))

    return checks


def _has_project_hook(hooks: dict[str, Any], event: str, matcher: str | None, command_needle) -> bool:
    needles = (command_needle,) if isinstance(command_needle, str) else tuple(command_needle)
    groups = hooks.get(event)
    if not isinstance(groups, list):
        return False
    for group in groups:
        if not isinstance(group, dict):
            continue
        if matcher is not None and group.get("matcher") not in (matcher, f"^{matcher}$"):
            continue
        for hook in group.get("hooks", []):
            if not isinstance(hook, dict) or hook.get("type") != "command":
                continue
            command = hook.get("command", "")
            if isinstance(command, str) and any(n in command for n in needles):
                return True
    return False


def _state_db_checks() -> list[dict[str, str]]:
    """Report readability of Codex's versioned state/goals SQLite databases.

    These power subagent/memory/goal measurement (codex-state). Absence is a
    WARN, not a FAIL: Codex creates them lazily once it records runtime state.
    """
    if detect_runtime() != "codex":
        return []
    status = codex_state.state_db_status()
    checks: list[dict[str, str]] = []
    if status["state_db"]:
        if status["state_readable"]:
            checks.append(_check("OK", "Codex state DB", status["state_db"]))
        else:
            checks.append(_check("WARN", "Codex state DB", f"{status['state_db']} present but no thread rows yet"))
    else:
        checks.append(_check("WARN", "Codex state DB", "no state_*.sqlite yet; subagent/memory metrics unavailable until Codex writes one"))
    if status["goals_present"]:
        checks.append(_check("OK", "Codex goals DB", status["goals_db"]))
    else:
        checks.append(_check("OK", "Codex goals DB", "no goals_*.sqlite yet (goals are opt-in)"))
    return checks


def run_checks(project: Path | None = None) -> list[dict[str, str]]:
    root = _repo_root()
    project = project or Path.cwd()
    checks = [
        _check("OK", "Repo root", str(root)),
        _check("OK", "Detected runtime", detect_runtime()),
        _check("OK", "Runtime home", str(runtime_home())),
    ]
    checks.extend(_codex_home_warnings())
    checks.extend(_state_db_checks())
    if _is_plugin_repo(root):
        checks.extend(_required_file_checks(root))
        checks.extend(_manifest_checks(root))
        checks.append(_check("OK", "Codex hook template", "generated by codex_install.py"))
    else:
        checks.extend(_skill_install_checks())
    checks.append(_compact_prompt_check())
    checks.append(_status_line_check())
    checks.append(_global_hook_check())
    checks.append(_stop_hook_activity_check())
    checks.extend(_hook_shell_check())
    checks.extend(_unproven_hook_checks())
    checks.extend(_global_hook_config_checks())
    checks.append(_project_hook_check(project))
    checks.extend(_project_feature_checks(project))
    return checks


def _print_text(checks: list[dict[str, str]]) -> None:
    print("\nToken Optimizer Codex Doctor")
    print("=" * 28)
    for check in checks:
        print(f"[{check['status']}] {check['name']}: {check['detail']}")
    counts = {status: sum(1 for check in checks if check["status"] == status) for status in ("OK", "WARN", "FAIL")}
    print(f"\nSummary: {counts['OK']} OK, {counts['WARN']} WARN, {counts['FAIL']} FAIL")
    print("\nThis checks Token Optimizer's Codex integration (token/optimization focus).")
    print("For generic Codex runtime/auth/network health, run the native `codex doctor`.")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Check Token Optimizer Codex adapter readiness.")
    parser.add_argument("--json", action="store_true", help="Emit machine-readable output")
    parser.add_argument("--project", default=".", help="Project directory whose .codex/hooks.json should be checked")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    project = Path(args.project).expanduser().resolve(strict=False)
    checks = run_checks(project=project)
    if args.json:
        print(json.dumps({"project": str(project), "checks": checks}, indent=2))
    else:
        _print_text(checks)
    return 1 if any(check["status"] == "FAIL" for check in checks) else 0


if __name__ == "__main__":
    raise SystemExit(main())
