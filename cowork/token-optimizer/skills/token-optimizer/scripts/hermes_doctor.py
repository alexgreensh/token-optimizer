#!/usr/bin/env python3
"""Hermes-specific install readiness checks for Token Optimizer."""

from __future__ import annotations

import argparse
import json
import math
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from hermes_probe_python import hermes_python as _hermes_python  # noqa: F401  (tests call it here)
from hermes_desktop_bar import desktop_bar_checks as _desktop_bar_checks
from hermes_probe_python import last_json_line as _last_json_line, outside_requires_python as _outside_requires_python
from runtime_env import detect_runtime, hermes_home, runtime_home

# Windows: a console-subsystem child (python.exe) flashes a console window
# unless the parent passes CREATE_NO_WINDOW. getattr -> 0 on POSIX,
# where creationflags=0 is an accepted no-op.
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

DASHBOARD_PORT = 24844
_PLUGIN_NAME = "token-optimizer"

# The plugin's __init__.py imports these three from its own directory, so
# they MUST be present for /token-optimizer, the dashboard launcher, and rollups
# to work. Earlier doctor only checked plugin.yaml + __init__.py and reported OK
# on a broken (payload-only) install.
REQUIRED_PLUGIN_FILES = (
    "plugin.yaml",
    "__init__.py",
    "hermes_hook_bridge.py",
    "adapter_mcp.py",
    "hermes_state.py",
    "hermes_session.py",
    "runtime_env.py",
    "spawn_utils.py",  # hermes_hook_bridge imports it at load time
    # v5.11.1: the installer always writes the measure-path locator when
    # measure.py exists; its absence means a broken / payload-only install.
    "measure-path",
)

# Hermes config: the plugin must be allow-listed under plugins.enabled.
_CONFIG_NAMES = ("config.yaml", "config.yml")
_ACTIVATION_SNIPPET = "plugins:\n  enabled:\n    - token-optimizer\n"

# Every hook the plugin registers (hermes/__init__.py HOOKS, hermes/plugin.yaml).
# A test pins all three lists together.
EXPECTED_HOOKS = {
    "pre_llm_call",
    "post_api_request",
    "pre_tool_call",
    "post_tool_call",
    "transform_terminal_output",
    "transform_tool_result",
    "pre_auxiliary_call",
    "post_compaction",
    "api_request_error",
    "subagent_start",
    "subagent_stop",
    "on_skill_lifecycle",
    "on_session_start",
    "on_session_end",
    "on_session_finalize",
    "on_session_reset",
    "on_session_delete",
}

# Missing checkout scripts silently disable the corresponding plugin features.
REQUIRED_ENGINE_SCRIPTS = (
    "hermes_tool_hooks.py", "adapter_mcp.py",
    "bash_compress_hook.py",
    "visibility_rule.py",
    "archive_result.py", "archive_retention.py",
    "builtin_tool_compress.py",
    "archive_verify.py",
    "context_intel.py",
    "read_cache.py", "hook_state_markers.py", "read_cache_ignore.py",  # the .contextignore helpers read_cache.py re-exports
    "delta_serve.py",
    "compact_markers.py",
    "process_identity.py",
    "session_store.py",
    "session_store_guard.py",
    "refetch_guard.py",
    "credential_patterns.py",
    # credential_patterns imports this at module import time (URL family split
    # under the 1,000-line ratchet); missing = import failure in the payload.
    "credential_url_patterns.py",
    # Imported at load time by a file above (tests/test_payload_load_time_imports.py).
    "bash_compress.py",
    "checkpoint_state.py",
    "codex_session.py",
    "hint_paths.py",
    "hook_io.py",
    "hook_provenance.py", "shipped_hook_templates.py",
    "hook_runtime.py", "session_activity.py",  # measure.py imports the top-level one at load
    "path_privacy.py",
    "plugin_env.py",
    "recovery_output.py",
    "refetch_fingerprint.py",
    "config_mutation.py",
    "feature_switch.py",
    "token_estimate.py",
    "context_delivery.py",
    "delta_diff.py",
    "read_delivery.py", "read_evidence.py",
    "read_savings.py",
    "reset_epoch.py",
    "runtime_env.py",
    "spawn_utils.py",
    "structure_map.py", "js_ts_strip.py",
)

# Copied into the plugin dir by hermes_install; a copy older than the checkout
# means the plugin runs stale code until the installer is re-run.
_COPIED_RUNTIME_MODULES = (
    "hermes_hook_bridge.py", "adapter_mcp.py",
    "hermes_state.py",
    "hermes_session.py",
    "runtime_env.py",
    "spawn_utils.py",
)

# Loads the INSTALLED plugin in a child process with a stand-in Hermes context
# and prints what register() actually registered. A child keeps the plugin's
# sys.path change and module state out of the doctor.
_REGISTRATION_PROBE = r"""
import importlib.util, json, sys
plugin_dir = sys.argv[1]
spec = importlib.util.spec_from_file_location("to_hermes_doctor_probe", plugin_dir + "/__init__.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)

class Ctx:
    def __init__(self):
        self.hooks, self.commands, self.cli, self.patterns = [], [], [], 0
    def register_hook(self, name, callback, **kw):
        if not callable(callback):
            raise TypeError(name)
        self.hooks.append(name)
    def register_command(self, name, *a, **k):
        self.commands.append(name)
    def register_cli_command(self, name, *a, **k):
        self.cli.append(name)
    def register_redaction_patterns(self, patterns):
        self.patterns = len(list(patterns))
        return self.patterns

ctx = Ctx()
module.register(ctx)
print(json.dumps({"hooks": ctx.hooks, "commands": ctx.commands, "cli": ctx.cli,
                  "patterns": ctx.patterns}))
"""

SKILL_INSTALL_FILES = (
    "SKILL.md",
    "scripts/hermes_install.py", "scripts/hermes_desktop_bar.py",
    "scripts/hermes_doctor.py",
    "scripts/hermes_probe_python.py",  # imported by hermes_doctor at load
    "scripts/py_trust.py",  # the probe's interpreter trust gate
    "scripts/measure.py",
    "scripts/session_store.py",
    "scripts/session_store_guard.py",
    "scripts/runtime_env.py",
    # Imported at load time by a file above (tests/test_payload_load_time_imports.py).
    "scripts/archive_verify.py", "scripts/antigravity_session.py",
    "scripts/checkpoint_state.py",
    "scripts/codex_io.py",
    "scripts/codex_session.py",
    "scripts/codex_state.py",
    "scripts/copilot_session.py",
    "scripts/credential_patterns.py",
    "scripts/credential_url_patterns.py",
    "scripts/cursor_session.py",
    "scripts/deterministic_candidates.py",
    "scripts/hermes_session.py",
    "scripts/hint_paths.py",
    "scripts/hook_io.py",
    "scripts/hook_provenance.py", "scripts/shipped_hook_templates.py",
    "scripts/hook_runtime.py", "scripts/hook_state_markers.py",
    "scripts/path_privacy.py",
    "scripts/plugin_env.py",
    "scripts/process_identity.py",
    "scripts/config_mutation.py",
    "scripts/feature_switch.py",
    "scripts/token_estimate.py",
    "scripts/context_delivery.py",
    "scripts/visibility_rule.py",
    "scripts/reset_epoch.py",
    "scripts/session_activity.py",
    "scripts/spawn_utils.py",
    "scripts/utf8_io.py",
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


def _skill_root() -> Path:
    return Path(__file__).resolve().parents[1]


def _check(status: str, name: str, detail: str) -> dict[str, str]:
    return {"status": status, "name": name, "detail": detail}


def _load_json(path: Path) -> tuple[Any | None, str | None]:
    try:
        return json.loads(path.read_text(encoding="utf-8")), None
    except (OSError, json.JSONDecodeError) as exc:
        return None, str(exc)


def _plugin_install_dir(hermes_root: Path) -> Path:
    return hermes_root / "plugins" / _PLUGIN_NAME


# ---------------------------------------------------------------------------
# Individual check groups
# ---------------------------------------------------------------------------

def _hermes_home_checks() -> list[dict[str, str]]:
    checks: list[dict[str, str]] = []
    home = hermes_home()
    raw = os.environ.get("HERMES_HOME", "").strip()

    if raw:
        requested = Path(raw).expanduser()
        try:
            requested_resolved = requested.resolve(strict=False)
        except (OSError, ValueError):
            requested_resolved = requested
        if requested_resolved != home.resolve(strict=False):
            checks.append(_check("FAIL", "HERMES_HOME", f"ignored unsafe HERMES_HOME={raw!r}; using {home}"))
        else:
            checks.append(_check("OK", "HERMES_HOME", str(home)))
    else:
        checks.append(_check("OK", "HERMES_HOME", f"default {home}"))

    if home.exists():
        checks.append(_check("OK", "Hermes home exists", str(home)))
    else:
        checks.append(_check("WARN", "Hermes home exists", f"{home} does not exist yet"))

    parent = home if home.exists() else home.parent
    if os.access(parent, os.W_OK):
        checks.append(_check("OK", "Hermes storage writable", str(parent)))
    else:
        checks.append(_check("FAIL", "Hermes storage writable", f"{parent} is not writable"))

    return checks


def _plugin_dir_checks() -> list[dict[str, str]]:
    """Check whether the plugin payload is installed in Hermes's plugins dir."""
    checks: list[dict[str, str]] = []
    hermes_root = hermes_home()
    plugin_dir = _plugin_install_dir(hermes_root)

    if not plugin_dir.exists():
        checks.append(
            _check(
                "FAIL",
                "Plugin directory",
                f"{plugin_dir} not found; run: python3 hermes_install.py",
            )
        )
        return checks

    checks.append(_check("OK", "Plugin directory", str(plugin_dir)))

    # Check required files exist.
    missing = [f for f in REQUIRED_PLUGIN_FILES if not (plugin_dir / f).exists()]
    if missing:
        checks.append(
            _check("FAIL", "Plugin files", f"missing: {', '.join(missing)}")
        )
    else:
        checks.append(
            _check("OK", "Plugin files", f"{', '.join(REQUIRED_PLUGIN_FILES)} present")
        )

    return checks


def _plugin_yaml_checks() -> list[dict[str, str]]:
    """Parse plugin.yaml and verify required hooks are declared."""
    try:
        import yaml  # type: ignore[import]
        _has_yaml = True
    except ImportError:
        _has_yaml = False

    hermes_root = hermes_home()
    plugin_dir = _plugin_install_dir(hermes_root)
    yaml_path = plugin_dir / "plugin.yaml"

    if not yaml_path.exists():
        return [_check("WARN", "plugin.yaml", f"{yaml_path} not found; skip hook declaration check")]

    if not _has_yaml:
        # Fall back to a simple text scan.
        try:
            text = yaml_path.read_text(encoding="utf-8")
        except OSError as exc:
            return [_check("FAIL", "plugin.yaml", str(exc))]
        declared = {line.strip().lstrip("- ").strip() for line in text.splitlines() if any(h in line for h in EXPECTED_HOOKS)}
        missing_hooks = EXPECTED_HOOKS - declared
        if missing_hooks:
            return [_check(
                "WARN",
                "Declared hooks",
                f"could not verify (PyYAML not installed); text scan missing: {', '.join(sorted(missing_hooks))}",
            )]
        return [_check("OK", "Declared hooks", "text scan found all expected hooks")]

    try:
        data = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        return [_check("FAIL", "plugin.yaml parse", str(exc))]

    if not isinstance(data, dict):
        return [_check("FAIL", "plugin.yaml", "not a YAML mapping")]

    checks: list[dict[str, str]] = []
    declared_hooks = set(data.get("hooks") or [])
    missing_hooks = EXPECTED_HOOKS - declared_hooks
    if missing_hooks:
        checks.append(
            _check("WARN", "Declared hooks", f"missing: {', '.join(sorted(missing_hooks))}")
        )
    else:
        checks.append(
            _check("OK", "Declared hooks", f"all {len(EXPECTED_HOOKS)} expected hooks declared")
        )

    version = data.get("version")
    if isinstance(version, str) and version.strip():
        checks.append(_check("OK", "Plugin version", version))
    else:
        checks.append(_check("WARN", "Plugin version", "missing or blank version in plugin.yaml"))

    return checks


def _registration_checks() -> list[dict[str, str]]:
    """Load the installed plugin and check every expected hook is registered.

    Reports each hook by name, so a Hermes user can see exactly which Token
    Optimizer features are live.
    """
    plugin_dir = _plugin_install_dir(hermes_home())
    init = plugin_dir / "__init__.py"
    if not init.is_file():
        return [_check("FAIL", "Registered hooks", f"{init} not found; re-run: python3 hermes_install.py")]
    if init.is_symlink():
        return [_check("FAIL", "Registered hooks", f"{init} is a symlink; re-run hermes_install.py")]
    try:
        result = subprocess.run(
            [sys.executable, "-c", _REGISTRATION_PROBE, str(plugin_dir)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            creationflags=_NO_WINDOW,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return [_check("WARN", "Registered hooks", f"could not load the plugin: {exc}")]
    data = None
    for line in reversed((result.stdout or "").strip().splitlines()):
        try:
            data = json.loads(line)
            break
        except ValueError:
            continue
    if not isinstance(data, dict):
        err = (result.stderr or "").strip().splitlines()
        return [_check("FAIL", "Registered hooks",
                       f"plugin failed to register: {err[-1] if err else 'no output'}")]
    registered = set(data.get("hooks") or [])
    missing = sorted(EXPECTED_HOOKS - registered)
    checks: list[dict[str, str]] = []
    if missing:
        checks.append(_check("FAIL", "Registered hooks",
                             f"{len(EXPECTED_HOOKS) - len(missing)}/{len(EXPECTED_HOOKS)}; "
                             f"not registered: {', '.join(missing)}; re-run: python3 hermes_install.py"))
    else:
        checks.append(_check("OK", "Registered hooks",
                             f"{len(EXPECTED_HOOKS)}/{len(EXPECTED_HOOKS)}: {', '.join(sorted(registered & EXPECTED_HOOKS))}"))
    if "token-optimizer" in (data.get("commands") or []):
        checks.append(_check("OK", "Slash command", "/token-optimizer registered"))
    else:
        checks.append(_check("WARN", "Slash command", "/token-optimizer not registered"))
    patterns = int(data.get("patterns") or 0)
    if patterns:
        checks.append(_check("OK", "Credential redaction", f"{patterns} patterns shared with Hermes's redactor"))
    else:
        checks.append(_check("WARN", "Credential redaction",
                             "no patterns registered (TOKEN_OPTIMIZER_HERMES_REDACTION=0, or credential_patterns.py not found)"))
    return checks


# Completeness is separate from the legacy healthy-output counts.
_MEASURE_PACKAGE_FILES = ('_measure/__init__.py', '_measure/_compat.py', '_measure/runtime.py', '_measure/pricing.py', '_measure/audit.py', '_measure/dashboard.py', '_measure/lifecycle.py', '_measure/sessions.py', '_measure/trends.py', '_measure/cache_policy.py', '_measure/daemon.py', '_measure/quality_archive.py', '_measure/continuity.py', '_measure/savings.py', '_measure/cli.py', '_measure/dashboard_history.py', '_measure/page_at_once.py', '_measure/dashboard_publish.py', '_measure/weekly_activity.py', '_measure/headline.py', '_measure/counted_position.py', '_measure/counted_pricing_v5.py', '_measure/transcript_backfill.py', '_measure/counted_subagents.py', '_measure/lean_resume_threshold.py', '_measure/output_reread.py', '_measure/session_effect.py', '_measure/structural_ledger.py', '_measure/structural_archives.py', '_measure/structural_listing.py', '_measure/structural_report.py', '_measure/structural_seed.py', '_measure/structural_value.py', '_measure/rework_metrics.py', '_measure/session_best.py', '_measure/savings_story.py', '_measure/savings_headline.py', '_measure/counted_orphans.py', '_measure/counted_cap.py', '_measure/archive_void_evidence.py', '_measure/cost_per_message_trend.py', '_measure/lean_resume_receivers.py', '_measure/routing_period.py', '_measure/fixture_context.py', '_measure/transcript_product.py', '_measure/periphery_exposure.py', '_measure/structure_funnel.py', '_measure/setup_attachment_counter.py', '_measure/first_read_outcomes.py', '_measure/setup_budget_monitor.py', '_measure/setup_connector_ledger.py', '_measure/first_call_context.py', '_measure/timestamp_cache.py', '_measure/token_type_split.py', '_measure/evidence_parallel.py', '_measure/ttl_period.py', '_measure/first_read_revive.py', '_measure/mcp_archive_tripwire.py', '_measure/compaction_survival.py', '_measure/archive_void_codex.py', '_measure/compression_fixture_void.py', '_measure/feature_health.py', '_measure/archive_health.py', '_measure/coverage_report.py', '_measure/file_refetch.py', '_measure/holdout_report.py', '_measure/structural_dedupe.py', '_measure/setup_step.py', '_measure/baseline_provenance.py', '_measure/like_for_like.py', '_measure/model_families.py', '_measure/own_price_card.py', '_measure/transcript_stream.py', '_measure/checkpoint_direction.py', '_measure/checkpoint_retention.py', '_measure/keepwarm_safety.py', '_measure/keepwarm_economics.py', '_measure/keepwarm_budget.py', '_measure/keepwarm_linux.py', '_measure/mod_action_booking.py', '_measure/mod_action_diagnostics.py', '_measure/mod_action_selftest.py', '_measure/install_baseline.py', '_measure/routing_credit.py', '_measure/mod_compaction_booking.py', '_measure/mod_fresh_booking.py', '_measure/quality_continuity.py', '_measure/quality_checkpoint.py', '_measure/quality_resume.py', '_measure/codex_quality.py', '_measure/lease_candidate_cleanup.py', '_measure/session_store_spool.py', '_measure/upgrade_drain_control.py', '_measure/compression_scan_checkpoint.py', '_measure/status_bar_lock.py', '_measure/session_flush_lock.py', '_measure/context_reset_marker.py', '_measure/holdout_fallback.py', '_measure/dashboard_heal_claim.py', '_measure/selfheal_guard.py', '_measure/config_cache.py', '_measure/setup_observation_cache.py', '_measure/status_bar_refresh.py', '_measure/routing_default.py', '_measure/pilot_report.py', '_measure/report_work.py', '_measure/nudge_followthrough.py', '_measure/runway_all_in.py', '_measure/session_activity.py', '_measure/routing_savings.py', '_measure/pt_resume_cues.py', '_measure/subscription_audits.py', '_measure/limit_units.py', '_measure/local_adapt.py', '_measure/prefix_cost.py', '_measure/poc_commands.py', '_measure/counted_closes.py', '_measure/counted_headline.py', '_measure/apply_safe.py', '_measure/autocompact_advice.py', '_measure/earlier_compaction.py', '_measure/cold_guard.py', '_measure/keepwarm_auto.py', '_measure/keepwarm_rearm.py', '_measure/next_actions.py', '_measure/change_list.py', '_measure/ttl_file_memo.py', '_measure/project_md_walk.py', '_measure/capacity_gain.py', '_measure/install_spend.py', '_measure/consent_inherited.py', '_measure/run_memo.py', '_measure/connector_cache.py', '_measure/dated_cards.py', '_measure/counted_foreign.py', '_measure/counted_markers.py', '_measure/refetch_credit.py', '_measure/same_era.py', '_measure/history_migration.py', '_measure/history_rebuild.py', '_measure/cleanup_targets.py', '_measure/schema_cost.py', '_measure/session_cleanup.py', '_measure/usage_coverage.py', '_measure/usage_evidence.py', '_measure/lever_savings.py', '_measure/lever_materialize.py', '_measure/shared_prefix_savings.py', '_measure/suggestion_savings.py', '_measure/skill_listing_savings.py', '_measure/skill_bodies.py', '_measure/dashboard_restart.py', '_measure/booked_correction.py', '_measure/tool_loading.py', '_measure/listing_trim.py', '_measure/instruction_reach.py', '_measure/trim_truth.py', '_measure/carry_netting.py', '_measure/booked_rows.py', '_measure/archive_proof.py', '_measure/own_note_price.py', '_measure/price_catchup.py', '_measure/setup_writes.py', '_measure/setup_subagents.py')


# ---------------------------------------------------------------------------
# Hook delivery
# ---------------------------------------------------------------------------
# "Registered hooks" loads the plugin against a stand-in context, so it passes
# even when the host never calls the callbacks. This check asks the host itself:
# it calls Hermes's own invoke_hook for pre_tool_call once, for a synthetic tool and
# only the plugin's callback, and reads the plugin's call counter before and after. It also compares the Hermes
# home key that dispatch ran under with the one the plugin recorded in its last
# real hook call (hook-delivery heartbeat).

_DELIVERY_PROBE = r"""
import json, sys
out = {}
try:
    import hermes_cli.plugins as P
    from hermes_constants import hermes_home_key
except Exception as exc:
    print(json.dumps({"error": "import", "detail": str(exc)[:200]}))
    raise SystemExit(0)
try:
    manager = (getattr(P, "_delivery_manager", None) or P.get_plugin_manager)()
    out["home_key"] = str(hermes_home_key())
    out["python"] = "%d.%d.%d" % sys.version_info[:3]
    try:
        from importlib.metadata import metadata
        out["requires_python"] = metadata("hermes-agent").get("Requires-Python")
    except Exception:
        out["requires_python"] = None
    callbacks = [cb for cb in manager._hooks.get("pre_tool_call", [])
                 if "_DELIVERY" in getattr(cb, "__globals__", {})]
    out["pre_tool_call_callbacks"] = len(manager._hooks.get("pre_tool_call", []))
    out["token_optimizer_uncounted"] = sum(
        1 for cb in manager._hooks.get("pre_tool_call", [])
        if "token_optimizer" in str(getattr(cb, "__module__", "")).replace("-", "_").lower()
        and "_DELIVERY" not in getattr(cb, "__globals__", {}))
    out["token_optimizer_callbacks"] = len(callbacks)
    if callbacks:
        counters = callbacks[0].__globals__.get("_DELIVERY_PROBES", callbacks[0].__globals__["_DELIVERY"])
        before = counters.get("pre_tool_call", {}).get("calls", 0)
        # Only our own callback runs: this throwaway process must not hand a synthetic tool call
        # to other plugins' policy hooks (a guard could block it or ask a human to approve it).
        everyone = manager._hooks["pre_tool_call"]
        manager._hooks["pre_tool_call"] = callbacks
        try:
            P.invoke_hook("pre_tool_call", tool_name=sys.argv[1], args={}, task_id="to-doctor-probe", session_id="")
        finally:
            manager._hooks["pre_tool_call"] = everyone
        out["calls_before"], out["calls_after"] = before, counters.get("pre_tool_call", {}).get("calls", 0)
except Exception as exc:
    out["error"] = "dispatch"
    out["detail"] = str(exc)[:200]
print(json.dumps(out))
"""


_LIVE_MAX_AGE_DAYS = 7


def _live_delivery(home: Path, plugin_dir: Path) -> tuple[dict[str, str], str | None, bool]:
    """(live check, recorded home hash, fresh). Only a real call recorded after the
    current install, within _LIVE_MAX_AGE_DAYS, can be OK. fresh = none such yet."""
    from hermes_hook_bridge import DELIVERY_FILE  # noqa: PLC0415

    name = "Hook delivery (live)"
    path = home / DELIVERY_FILE
    installed = max((p.stat().st_mtime for p in (plugin_dir / "__init__.py", plugin_dir / "measure-path")
                     if p.is_file()), default=0.0)
    beat, _ = _load_json(path)
    hooks = beat.get("hooks") if isinstance(beat, dict) else None
    if not isinstance(hooks, dict) or not hooks:
        others = [n for n, root in _profile_homes(home) if root != home and (root / DELIVERY_FILE).is_file()]
        hint = f"; profiles with a recorded call: {', '.join(others)}" if others else ""
        return (_check("WARN", name, f"no real hook call recorded yet in {path}{hint}. Next step: start a Hermes "
                       "session in this home, let it run one tool call, then re-run hermes-doctor"), None, True)

    def _num(value: Any, cast: Any) -> Any:
        try:
            return cast(value or 0)
        except (TypeError, ValueError, OverflowError):
            return cast(0)

    calls = {str(k): _num(v.get("calls"), int) for k, v in hooks.items() if isinstance(v, dict)}
    pre = hooks.get("pre_tool_call") if isinstance(hooks.get("pre_tool_call"), dict) else {}
    last = _num(pre.get("last"), float)  # only the real tool hook's own stamp, finite and not ahead
    last = last if math.isfinite(last) and 0 < last <= time.time() + 300 else 0.0
    recorded = beat.get("home_hash") if isinstance(beat.get("home_hash"), str) else None
    age = f"{max(0, int((time.time() - last) // 60))} min ago" if last else "unknown time"
    detail = (f"last real hook call {age}, home hash {recorded or '?'}, python {beat.get('python', '?')}, "
              + ", ".join(f"{k} x{v}" for k, v in sorted(calls.items())))
    if calls.get("pre_tool_call", 0) <= 0 or not last:
        return (_check("WARN", name, f"{detail}; no pre_tool_call from a real session yet, "
                       "so tool hooks are unconfirmed"), recorded, False)
    if last < installed:
        return (_check("WARN", name, f"{detail}; that call predates the current install, so it proves nothing "
                       "about this one. Next step: run one Hermes tool call, then re-run hermes-doctor"), recorded, True)
    if time.time() - last > _LIVE_MAX_AGE_DAYS * 86400:
        return (_check("WARN", name, f"{detail}; older than {_LIVE_MAX_AGE_DAYS} days, so hooks may have stopped "
                       "since. Next step: run one Hermes tool call, then re-run hermes-doctor"), recorded, False)
    if not recorded:
        return (_check("WARN", name, f"{detail}; the record has no home hash, so it cannot be tied to this "
                       "home. Next step: run one Hermes tool call, then re-run hermes-doctor"), None, False)
    return _check("OK", name, detail), recorded, False


def _delivery_checks() -> list[dict[str, str]]:
    from hermes_hook_bridge import home_hash, home_hash_forms  # noqa: PLC0415

    name = "Hook dispatch (synthetic probe)"
    home = hermes_home()
    plugin_dir = _plugin_install_dir(home)
    if not (plugin_dir / "__init__.py").is_file():
        return []  # the plugin-dir check already reports this
    live, recorded, fresh = _live_delivery(home, plugin_dir)
    # A synthetic call is never proof that real sessions fire hooks: success is INFO,
    # and before any real call since this install, nothing here is worse than WARN.
    bad = "WARN" if fresh else "FAIL"
    nxt = "" if not fresh else "; next step: enable the plugin in that home, run one Hermes tool call, re-run"
    checks = _probe_checks(name, home, bad, nxt)
    key = next((c.pop("_key") for c in checks if "_key" in c), None)
    if live["status"] != "OK":
        return checks + [live]
    if key is not None and home_hash(key) != recorded:
        live = _check(bad, live["name"], f"{live['detail']}; Hermes now resolves home hash {home_hash(key)} "
                      f"({key}). Hermes keeps one plugin manager per home key, so tool calls that resolve "
                      "another home reach a manager without this plugin (a likely, not proven, cause)")
    elif key is None and recorded not in home_hash_forms(home):
        live = _check("WARN", live["name"], f"{live['detail']}; that hash is not the hash of {home}, so the "
                      "call came from another home or profile and proves nothing about this one")
    probe = next((c for c in checks if c["name"] == name), None)
    if live["status"] == "OK" and (probe is None or probe["status"] != "INFO"):
        why = probe["detail"] if probe else "the dispatch probe returned no result"
        live = _check("WARN", live["name"], f"{live['detail']}; not OK because the dispatch probe failed "
                      f"({why[:160]}), so this home's dispatch is unconfirmed")
    return checks + [live]


def _probe_checks(name: str, home: Path, bad: str, nxt: str) -> list[dict[str, str]]:
    python, why = _hermes_python()
    if python is None:
        return [_check("WARN", name, f"{why}; set TOKEN_OPTIMIZER_HERMES_PYTHON to a trusted Python that runs Hermes")]
    checks = _probe_run(name, home, bad, nxt, python)
    for check in checks if why else []:
        if check["name"] == name:
            check["detail"] = f"{why}; {check['detail']}"
    return checks


def _probe_run(name: str, home: Path, bad: str, nxt: str, python: str) -> list[dict[str, str]]:
    try:
        # Empty private cwd (`python -c` puts it first on sys.path); -E drops the shell's PYTHON* overrides.
        with tempfile.TemporaryDirectory(prefix="to-hermes-probe-") as cwd:
            result = subprocess.run(
                [python, "-E", "-X", "utf8", "-c", _DELIVERY_PROBE, "token_optimizer_doctor_probe"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=60, creationflags=_NO_WINDOW, cwd=cwd,
            )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return [_check("WARN", name, f"could not run the Hermes hook probe with {python}: {exc}")]
    probe = _last_json_line(result.stdout)
    if probe is None or probe.get("error") == "import":
        return [_check("WARN", name,
                       f"hermes_cli is not importable from {python}; set TOKEN_OPTIMIZER_HERMES_PYTHON "
                       "to the Python that runs Hermes to test real hook delivery")]
    checks: list[dict[str, str]] = []
    spec = probe.get("requires_python")
    if _outside_requires_python(str(probe.get("python", "")), spec):
        checks.append(_check("WARN", "Hermes Python version",
                             f"Hermes runs on Python {probe.get('python')}, outside its declared requires-python "
                             f"({spec}); unsupported versions can break host internals (not proven as the cause "
                             "of missing hooks)"))
    if probe.get("error"):
        return checks + [_check("WARN", name, f"Hermes dispatch probe failed: {probe.get('detail', '')}")]
    key = probe.get("home_key", "?")
    try:
        mine = os.path.normcase(str(home.resolve()))
    except OSError:
        mine = os.path.normcase(str(home))
    if key != "?" and os.path.normcase(str(key)) != mine:
        checks.append(_check("WARN", "Hermes home",
                             f"Hermes resolves its home to {key} but this doctor inspected {mine}; "
                             "set HERMES_HOME to the one Hermes runs with and re-run"))
    if not probe.get("token_optimizer_callbacks") and probe.get("token_optimizer_uncounted"):
        return checks + [_check("WARN", name,
                                "the installed plugin predates delivery counters, so hook delivery cannot be "
                                "tested; re-run: python3 hermes_install.py")]
    if not probe.get("token_optimizer_callbacks"):
        return checks + [_check(bad, name,
                                f"Hermes has no token-optimizer callback for pre_tool_call under home {key} "
                                f"({probe.get('pre_tool_call_callbacks', 0)} other callbacks): the plugin is not "
                                f"loaded there; check plugins.enabled in that home's config.yaml and "
                                f"`hermes plugins list`{nxt}")]
    if int(probe.get("calls_after", 0)) > int(probe.get("calls_before", 0)):
        res = _check("INFO", name, f"a test call through Hermes's invoke_hook reached the plugin (home {key}); "
                     "this does not prove real sessions deliver hooks, see Hook delivery (live)")
    else:
        res = _check(bad, name, f"Hermes's invoke_hook ran but the plugin callback was not called "
                     f"(home {key}); hooks register but are not delivered{nxt}")
    res["_key"] = key if key != "?" else None
    return checks + [res]


def _engine_checks() -> list[dict[str, str]]:
    """The checkout the plugin points at must hold every engine script."""
    plugin_dir = _plugin_install_dir(hermes_home())
    locator = plugin_dir / "measure-path"
    try:
        measure_py = Path(locator.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return [_check("FAIL", "Engine scripts", f"cannot read {locator}; re-run: python3 hermes_install.py")]
    sdir = measure_py.parent
    missing = [name for name in REQUIRED_ENGINE_SCRIPTS if not (sdir / name).is_file()]
    missing += [name for name in _MEASURE_PACKAGE_FILES if not (sdir / name).is_file()]
    if missing:
        return [_check("FAIL", "Engine scripts",
                       f"missing in {sdir}: {', '.join(missing)}; update the Token Optimizer checkout")]
    return [_check("OK", "Engine scripts", f"{len(REQUIRED_ENGINE_SCRIPTS)} present in {sdir}")]


def _stale_files(plugin_dir: Path) -> list[str]:
    """Installed plugin files that differ from this checkout's copies."""
    import hashlib  # noqa: PLC0415

    here = Path(__file__).resolve().parent
    stale = []
    for name in _COPIED_RUNTIME_MODULES:
        src, dst = here / name, plugin_dir / name
        try:
            if src.is_file() and dst.is_file() and \
                    hashlib.sha256(src.read_bytes()).digest() != hashlib.sha256(dst.read_bytes()).digest():
                stale.append(name)
        except OSError:
            continue
    for name in ("__init__.py", "plugin.yaml"):
        src, dst = _repo_root() / "hermes" / name, plugin_dir / name
        try:
            if src.is_file() and dst.is_file() and src.read_bytes() != dst.read_bytes():
                stale.append(name)
        except OSError:
            continue
    return stale


def _freshness_checks() -> list[dict[str, str]]:
    """WARN when the installed copies or plugin version lag the checkout."""
    plugin_dir = _plugin_install_dir(hermes_home())
    if not plugin_dir.is_dir():
        return []
    stale = _stale_files(plugin_dir)
    if stale:
        return [_check("WARN", "Installed copy up to date",
                       f"differs from this checkout: {', '.join(stale)}; re-run: python3 hermes_install.py")]
    return [_check("OK", "Installed copy up to date", "plugin files match this checkout")]


def _bridge_smoke_check() -> list[dict[str, str]]:
    """Run the installed bridge's __main__ smoke test.

    hermes_hook_bridge.py's __main__ locates measure.py and exits 0 (OK) or 1
    (WARN/not found). We invoke it as a subprocess to confirm the installed copy
    can actually resolve measure.py via the measure-path locator.
    """
    hermes_root = hermes_home()
    plugin_dir = _plugin_install_dir(hermes_root)
    bridge = plugin_dir / "hermes_hook_bridge.py"

    if not bridge.exists():
        return [_check(
            "FAIL",
            "Bridge smoke test",
            f"{bridge} not found; re-run: python3 hermes_install.py",
        )]

    # v5.11.1: the installer copies a regular file. A symlink here means a
    # tampered/relocated install -- FAIL before executing it (don't run code
    # from an unexpected target).
    if bridge.is_symlink():
        return [_check(
            "FAIL",
            "Bridge smoke test",
            f"{bridge} is a symlink; re-run hermes_install.py",
        )]

    try:
        result = subprocess.run(
            [sys.executable, str(bridge)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            creationflags=_NO_WINDOW,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return [_check("WARN", "Bridge smoke test", f"could not run: {exc}")]

    if result.returncode == 0:
        return [_check("OK", "Bridge smoke test", (result.stdout or "").strip() or "bridge resolves measure.py")]
    return [_check(
        "FAIL",
        "Bridge smoke test",
        f"{(result.stdout or result.stderr or 'bridge could not locate measure.py').strip()}; "
        "re-run: python3 hermes_install.py",
    )]


def _activation_check() -> list[dict[str, str]]:
    """WARN if token-optimizer is not allow-listed under plugins.enabled.

    Hermes (v0.15.x) requires explicit allow-listing; directory presence is not
    enough. Uses the same dual approach as _plugin_yaml_checks (PyYAML if
    importable, else a conservative text scan).
    """
    hermes_root = hermes_home()
    cfg = _config_path(hermes_root)

    snippet_hint = f"add to Hermes config:\n{_ACTIVATION_SNIPPET}"

    if cfg is None:
        return [_check(
            "WARN",
            "Plugin activation",
            f"no Hermes config found in {hermes_root}; {snippet_hint}",
        )]

    try:
        text = cfg.read_text(encoding="utf-8")
    except OSError as exc:
        return [_check("WARN", "Plugin activation", f"could not read {cfg}: {exc}")]

    if _config_enables_plugin(text):
        # v5.11.1: use the full path, not just the basename, so the OK
        # message is unambiguous about which config was checked.
        return [_check("OK", "Plugin activation", f"token-optimizer allow-listed in {cfg}")]
    return [_check(
        "WARN",
        "Plugin activation",
        f"token-optimizer not under plugins.enabled in {cfg}; {snippet_hint}",
    )]


def _config_path(hermes_root: Path) -> Path | None:
    for name in _CONFIG_NAMES:
        candidate = hermes_root / name
        if candidate.exists():
            return candidate
    return None


def _config_enables_plugin(text: str) -> bool:
    """Is token-optimizer listed under plugins.enabled in this config text?"""
    enabled = False
    try:
        import yaml  # type: ignore[import]  # noqa: PLC0415
        data = yaml.safe_load(text)
        if isinstance(data, dict):
            plugins = data.get("plugins")
            if isinstance(plugins, dict):
                listed = plugins.get("enabled")
                if isinstance(listed, list):
                    enabled = _PLUGIN_NAME in [str(x).strip() for x in listed]
    except Exception:  # noqa: BLE001 — PyYAML absent or unparseable; fall back to text scan
        enabled = _activation_text_scan(text)
    return enabled


def _profile_homes(home: Path) -> list[tuple[str, Path]]:
    """Every Hermes profile next to ``home``: the root home plus profiles/<name>.

    Empty for a single-profile setup (no profiles directory), so the doctor
    only talks about profiles to people who have them.
    """
    root = home.parent.parent if home.parent.name == "profiles" else home
    profiles_dir = root / "profiles"
    try:
        named = sorted(
            (d.name, d) for d in profiles_dir.iterdir() if d.is_dir() and not d.is_symlink()
        )
    except OSError:
        return []
    if not named:
        return []
    return [("default", root), *named]


def _profile_checks() -> list[dict[str, str]]:
    """One line per Hermes profile: is the plugin installed, enabled, current?

    With gateway.multiplex_profiles one gateway runs every profile's hooks,
    and each profile only reports into its own dashboard when the plugin is
    installed and allow-listed THERE. A profile left on an older install keeps
    the old behavior, so name it.
    """
    profiles = _profile_homes(hermes_home())
    if not profiles:
        return []
    states: list[str] = []
    fixes: list[str] = []
    for name, root in profiles:
        if not (_plugin_install_dir(root) / "__init__.py").is_file():
            states.append(f"{name}: not installed")
            continue
        cfg = _config_path(root)
        try:
            enabled = cfg is not None and _config_enables_plugin(cfg.read_text(encoding="utf-8"))
        except OSError:
            enabled = False
        stale = _stale_files(_plugin_install_dir(root))
        problems = ([] if enabled else ["not enabled"]) + (["out of date"] if stale else [])
        states.append(f"{name}: {', '.join(problems) if problems else 'installed, enabled, current'}")
        if problems:
            fixes.append(f"HERMES_HOME={root} python3 measure.py hermes-install --enable")
    detail = "; ".join(states)
    if fixes:
        return [_check("WARN", "Hermes profiles", f"{detail}. Fix: " + " ; ".join(fixes))]
    return [_check("OK", "Hermes profiles", detail)]


def _activation_text_scan(text: str) -> bool:
    """Conservative scan for token-optimizer under plugins.enabled (no PyYAML).

    Single source of truth lives in hermes_install._enabled_in_text (the
    installer and doctor must agree on what "activated" means). The two
    scripts always ship side by side, so the import cannot miss in a healthy
    install; if it somehow does, report not-enabled (WARN) rather than crash.
    """
    try:
        from hermes_install import _enabled_in_text  # noqa: PLC0415
    except Exception:  # noqa: BLE001 -- v5.11.1: any import failure
        # (ImportError, but also a SyntaxError in a half-written install or a
        # surprise at module top-level) must degrade to not-enabled, not crash
        # the doctor.
        return False
    return _enabled_in_text(text)


def _state_db_checks() -> list[dict[str, str]]:
    """Check readability of ~/.hermes/state.db."""
    checks: list[dict[str, str]] = []
    hermes_root = hermes_home()
    db_path = hermes_root / "state.db"

    if not db_path.exists():
        checks.append(
            _check(
                "WARN",
                "state.db",
                f"{db_path} not found; Hermes creates it on first session",
            )
        )
        return checks

    conn = None
    try:
        # H-2: build the file: URI via Path.as_uri() rather than string
        # interpolation. A path containing '?' would start the query string
        # early and could drop or override mode=ro (opening read-write).
        uri = f"{Path(db_path).as_uri()}?mode=ro&immutable=1"
        conn = sqlite3.connect(uri, uri=True, timeout=5)
        conn.execute("PRAGMA query_only = ON")
        conn.execute("PRAGMA busy_timeout=3000")
        row = conn.execute("SELECT COUNT(*) FROM sessions").fetchone()
        session_count = row[0] if row else 0
        checks.append(
            _check("OK", "state.db readable", f"{db_path} ({session_count} sessions)")
        )
    except sqlite3.OperationalError as exc:
        msg = str(exc)
        if "no such table" in msg:
            checks.append(
                _check("WARN", "state.db", f"{db_path} exists but sessions table absent (no sessions yet)")
            )
        elif "unable to open" in msg or "locked" in msg:
            checks.append(_check("FAIL", "state.db", f"cannot open read-only: {exc}"))
        else:
            checks.append(_check("WARN", "state.db", f"unexpected error: {exc}"))
    except Exception as exc:  # noqa: BLE001
        checks.append(_check("FAIL", "state.db", f"unexpected error: {exc}"))
    finally:
        if conn is not None:
            conn.close()

    return checks


def _dashboard_port_check() -> dict[str, str]:
    """Check whether dashboard port 24844 is available (not already in use)."""
    port = DASHBOARD_PORT
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(1)
            result = sock.connect_ex(("127.0.0.1", port))
        if result == 0:
            # Port is occupied — could be our own dashboard or something else.
            return _check("OK", f"Dashboard port {port}", f"port {port} in use (dashboard may already be running)")
        return _check("OK", f"Dashboard port {port}", f"port {port} is free")
    except OSError as exc:
        return _check("WARN", f"Dashboard port {port}", f"could not probe: {exc}")


def _skill_install_checks() -> list[dict[str, str]]:
    root = _skill_root()
    missing = [rel for rel in SKILL_INSTALL_FILES if not (root / rel).exists()]
    missing += ['scripts/' + rel for rel in _MEASURE_PACKAGE_FILES
                if not (root / 'scripts' / rel).is_file()]
    if missing:
        return [_check("FAIL", "Installed skill files", ", ".join(missing))]
    return [
        _check("OK", "Install shape", f"standalone Hermes skill at {root}"),
        _check("OK", "Installed skill files", f"{len(SKILL_INSTALL_FILES)} present"),
    ]


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------

def run_checks() -> list[dict[str, str]]:
    checks = [
        _check("OK", "Detected runtime", detect_runtime()),
        _check("OK", "Runtime home", str(runtime_home())),
    ]
    checks.extend(_hermes_home_checks())
    checks.extend(_skill_install_checks())
    checks.extend(_plugin_dir_checks())
    checks.extend(_plugin_yaml_checks())
    checks.extend(_bridge_smoke_check())
    checks.extend(_registration_checks())
    checks.extend(_delivery_checks())
    checks.extend(_engine_checks())
    checks.extend(_freshness_checks())
    checks.extend(_activation_check() + _desktop_bar_checks())
    checks.extend(_profile_checks())
    checks.extend(_state_db_checks())
    checks.append(_dashboard_port_check())
    return checks


def _print_text(checks: list[dict[str, str]]) -> None:
    print("\nToken Optimizer Hermes Doctor")
    print("=" * 29)
    for check in checks:
        print(f"[{check['status']}] {check['name']}: {check['detail']}")
    counts = {
        status: sum(1 for c in checks if c["status"] == status)
        for status in ("OK", "WARN", "FAIL")
    }
    print(f"\nSummary: {counts['OK']} OK, {counts['WARN']} WARN, {counts['FAIL']} FAIL")
    print("\nThis checks Token Optimizer's Hermes integration.")
    print("For generic Hermes runtime health, run the native Hermes diagnostics.")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Check Token Optimizer Hermes adapter readiness."
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    checks = run_checks()
    if args.json:
        print(json.dumps({"checks": checks}, indent=2))
    else:
        _print_text(checks)
    return 1 if any(c["status"] == "FAIL" for c in checks) else 0


if __name__ == "__main__":
    raise SystemExit(main())
