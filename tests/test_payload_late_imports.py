"""Every module of ours that a copied file imports, inside functions too, is copied along or named here.

tests/test_payload_load_time_imports.py sees only what a file imports while it loads. An import inside
a function fails later, in the middle of a hook. This one reads them all, for every host that copies
files instead of running the complete folder. A gap needs a reason in ALLOWED, and a gap that no longer
exists must leave the list.
"""
import ast

import pytest

from test_payload_load_time_imports import COPIES, LISTS, SCRIPTS, _files, _targets

HOSTS = {module.split("_")[0]: (module, name) for module, name in LISTS
         if module in COPIES or name == "_RUNTIME_MODULES"}
BRIDGES = "antigravity copilot cursor grok"

# (reason, hosts, "importer > missing module" ...). "Caught" = the import stands in a try that catches it.
ALLOWED = [
    ("The shell wrapper starts from the complete folder (adapter_bash_compress.build_command). The copy only lends helpers.",
     BRIDGES, """bash_compress.py > measure.py, bash_compress.py > go_cargo_test_compress.py, bash_compress.py > hook_state_markers.py,
     bash_compress.py > token_estimate.py, post_run_classify.py > build_output_compress.py, post_run_classify.py > compression_log.py,
     post_run_classify.py > pipeline_analyzer.py, post_run_classify.py > token_estimate.py, visibility_rule.py > archive_result.py,
     visibility_rule.py > builtin_tool_compress.py, visibility_rule.py > token_estimate.py, wrapper_booking.py > hook_bg_queue.py"""),
    ("Devin's capture adapter ships a smaller engine and calls compress() only: caught there, or behind main().",
     "devin", """bash_compress.py > command_compress_extra.py, bash_compress.py > emit_safety_gate.py, bash_compress.py > go_cargo_test_compress.py,
     bash_compress.py > hook_state_markers.py, bash_compress.py > measure.py, bash_compress.py > visibility_rule.py,
     bash_compress.py > wrapper_booking.py, bash_search_results.py > visibility_rule.py, preserved_reinject.py > visibility_rule.py,
     post_run_classify.py > build_output_compress.py, post_run_classify.py > compression_log.py, post_run_classify.py > pipeline_analyzer.py"""),
    ("Caught: without it the default location or the plain answer is used.",
     BRIDGES + " devin hermes", """credential_patterns.py > hook_state_markers.py, refetch_fingerprint.py > hook_state_markers.py,
     runtime_env.py > process_identity.py, runtime_env.py > refetch_fingerprint.py, hermes_hook_bridge.py > plugin_env.py"""),
    ("Only runs when the runtime is Devin.", BRIDGES + " hermes", "runtime_env.py > devin_state.py"),
    ("The bridges use atomic_write_json. Only the Codex installer edits a config.",
     BRIDGES, """codex_io.py > config_mutation.py, codex_io.py > _measure/__init__.py, codex_io.py > _measure/_vendor/__init__.py,
     codex_io.py > _measure/_vendor/tomli/__init__.py"""),
    ("The bridges use has_shell_expansion only.", BRIDGES, "devin_hooks.py > devin_state.py"),
    ("The bridges read their own input. These branches belong to Codex, to large Reads and to a running trial.",
     BRIDGES, "hook_io.py > holdout.py, hook_io.py > codex_session.py, hook_io.py > big_noncode_read.py"),
    ("Scores are made by the report from the complete folder, and every caller falls back.",
     BRIDGES + " hermes", """hermes_session.py > _measure/__init__.py, hermes_session.py > _measure/quality_continuity.py,
     hermes_session.py > _measure/dated_cards.py, hermes_session.py > measure.py, hermes_session.py > credential_patterns.py,
     cursor_quality.py > _measure/quality_continuity.py"""),
    ("The plugin asks immutable() only. The rest runs from the complete folder (hermes_tool_hooks).",
     "hermes", """adapter_mcp.py > refetch_fingerprint.py, adapter_mcp.py > recovery_output.py, adapter_mcp.py > refetch_guard.py,
     adapter_mcp.py > hook_io.py, adapter_mcp.py > archive_result.py"""),
    ("Cursor borrows the redaction. Its bridge never runs this file as a hook.",
     "cursor", """archive_result.py > hook_bg_queue.py, archive_result.py > _measure/refetch_credit.py, archive_result.py > compression_log.py"""),
    ("Cursor asks which files qualify (cursor_read_cache) and never calls handle_read or the map of related files.",
     "cursor", """read_cache.py > _measure/structure_funnel.py, read_cache.py > _measure/first_read_revive.py,
     read_cache.py > _measure/periphery_exposure.py, read_cache.py > codemap_reread.py, read_cache.py > compression_log.py,
     read_cache.py > context_pressure.py, read_cache.py > detectors/__init__.py, read_cache.py > detectors/pdf_ingestion.py,
     read_cache.py > postcompact_reread.py, read_savings.py > compression_log.py, delta_serve.py > compression_log.py,
     structure_map.py > _measure/periphery_exposure.py"""),
    ("Queued by activity_tracker and context_intel only, which Cursor does not have. The other two are caught.",
     "cursor", """_measure/session_store_spool.py > activity_tracker.py, _measure/session_store_spool.py > context_intel.py,
     _measure/session_store_spool.py > hook_bg_queue.py, _measure/session_store_spool.py > _measure/lever_materialize.py"""),
    ("Cursor calls capture_checkpoint_fast only, not the session-end handler.",
     "cursor", """hook_checkpoint_fast.py > session_end.py, hook_checkpoint_fast.py > hook_bg_queue.py,
     hook_checkpoint_fast.py > _measure/keepwarm_safety.py"""),
    ("Caught: the old checkpoint route, only when it is asked for.", "cursor", "cursor_bridge_checkpoint.py > measure.py"),
]


def _late(rel):
    """Our modules that `rel` imports inside any function."""
    package = rel.split("/")[0] if "/" in rel else ""
    found = set()
    for function in ast.walk(ast.parse((SCRIPTS / rel).read_text(encoding="utf-8"))):
        if isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for node in ast.walk(function):
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    found.update(_targets(node, package))
    return found


def _gaps(files):
    return {f"{rel} > {need}" for rel in files for need in _late(rel) if need not in files}


def _allowed(host):
    return {" ".join(pair.split()) for _, hosts, pairs in ALLOWED if host in hosts.split() for pair in pairs.split(",")}


@pytest.mark.parametrize("host", sorted(HOSTS))
def test_every_late_import_is_copied_or_has_a_reason(host):
    new = _gaps(_files(*HOSTS[host])) - _allowed(host)
    assert not new, f"{host}: add the file to {'.'.join(HOSTS[host])}, or give a reason in ALLOWED: {sorted(new)}"


def test_no_reason_outlives_its_gap():
    gaps = {host: _gaps(_files(*key)) for host, key in HOSTS.items()}
    for reason, hosts, pairs in ALLOWED:
        for pair in (" ".join(p.split()) for p in pairs.split(",")):
            assert any(pair in gaps[host] for host in hosts.split()), f"{pair}: no host needs this any more ({reason})"


def test_the_six_copying_hosts_are_all_here():
    assert set(HOSTS) == {"antigravity", "copilot", "cursor", "devin", "grok", "hermes"}


def test_the_scan_sees_an_import_inside_a_function():
    files = _files("cursor_install", "_PAYLOAD_MODULES")
    assert "archive_result.py > shown_lines.py" in _gaps(files - {"shown_lines.py"}) - _allowed("cursor")
