"""Source-only imports for the installed payload. Never trust cached bytecode."""
import importlib.abc
import importlib.util
import hashlib
import json
import os
from pathlib import Path
import stat
import sys

PAYLOAD = ('devin_compress.py', 'devin_state.py', 'devin_doctor.py', 'devin_verify.py', 'devin_source.py',
           'bash_compress.py', 'post_run_classify.py', 'preserved_reinject.py', 'bash_search_results.py', 'bash_whitelist.py', 'credential_patterns.py',
           'credential_url_patterns.py',
           'token_estimate.py', 'command_filters.py', 'runtime_env.py', 'py_trust.py', 'plugin_env.py', 'refetch_fingerprint.py',
           '_tomli.py', 'devin_hooks.py', 'process_identity.py')
ALLOWED_MODULES = frozenset(Path(name).stem for name in PAYLOAD)

# Repo names outside the installed closure must never fall back to sys.path.
REPO_MODULES = frozenset((
    '_measure', '_tomli', 'hook_late_output', 'hook_skip_log', 'lean_resume_carry', 'structural',
    'activity_tracker', 'adapter_bash_compress', 'adapter_hook_command', 'adapter_mcp',
    'antigravity_doctor', 'antigravity_hook_bridge', 'antigravity_install',
    'antigravity_proto', 'antigravity_session', 'antigravity_state', 'archive_result', 'archive_retention',
    'bash_compress', 'bash_search_results', 'bash_compress_hook', 'bash_hook', 'bash_whitelist', 'benchmark', 'big_noncode_read', 'delta_serve', 'cloud_kit',
    'build_output_compress', 'compact_markers', 'process_identity', 'codex_command_compress', 'codex_compact_prompt', 'codex_doctor',
    'codex_hook_bridge', 'codex_hook_provenance', 'codex_install', 'codex_io', 'codex_log_index', 'codex_models',
    'codex_session', 'codex_state', 'codex_statusline', 'command_filters',
    'compression_backfill', 'compression_log', 'config_mutation', 'feature_switch', 'context_delivery', 'context_intel', 'context_pressure',
    'copilot_doctor', 'copilot_hook_bridge', 'copilot_install', 'copilot_session',
    'copilot_state', 'copilot_vscode', 'cowork_doctor', 'cowork_install',
    'credential_patterns', 'heal_report', 'quality_silence', 'hook_heal', 'hook_provenance', 'owned_hooks',
    'shipped_hook_templates', 'shipped_starter_hooks', 'cursor_doctor', 'cursor_hook_bridge', 'cursor_install',
    'cursor_session', 'cursor_state', 'dashboard_assets', 'delta_diff', 'detectors', 'deterministic_candidates',
    'devin_compress', 'devin_doctor', 'devin_hooks', 'devin_install', 'devin_source', 'devin_state',
    'devin_verify', 'go_cargo_test_compress', 'command_compress_extra', 'grok_doctor', 'grok_hook_bridge', 'grok_install', 'grok_session',
    'grok_state',
    'hermes_desktop_bar', 'hermes_doctor', 'hermes_probe_python', 'hermes_hook_bridge', 'hermes_install', 'hermes_session',
    'hermes_state', 'hermes_tool_hooks', 'hook_io', 'hook_runtime', 'injection', 'install_reconcile', 'measure',
    'outline', 'pipeline_analyzer', 'plugin_env', 'py_trust', 'quality_cache_gate',
    'read_cache', 'read_cache_ignore', 'read_delivery', 'read_evidence', 'read_savings', 'recovery_output', 'refetch_fingerprint', 'refetch_guard', 'routing_advisor',
    'reset_epoch', 'routing_worker', 'runtime_env', 'session_activity', 'session_end', 'session_store', 'spawn_utils', 'structure_map', 'structure_map_ts', 'js_ts_strip',
    'structure_replay', 'thrash_guard', 'token_estimate', 'tool_search_diagnostic', 'transcript_scan_bound', 'utf8_io', 'archive_window', 'checkpoint_state',
    'cursor_audit',
    'cursor_coach',
    'cursor_bridge_checkpoint', 'cursor_bridge_payload', 'cursor_bridge_rewrite', 'cursor_bridge_rollup',
    'credential_url_patterns',
    'cursor_quality',
    'cursor_read_cache',
    'cursor_statusline',
    'cursor_thrash',
    'cursor_transcript',
    # Added by the 5.13.69 merges (pristine, codemap, quiet, coverage).
    'archive_verify', 'codemap', 'codemap_hint', 'codemap_index', 'codemap_ledger', 'codemap_reread',
    'coverage_funnel', 'hint_paths', 'holdout', 'post_run_classify', 'large_transcripts', 'preserved_reinject', 'session_store_guard',
    # Added by 5.13.70+ (settings backup + builtin tools + pipe/file compress + visibility rule + emit safety gate + benchmark fixtures dir).
    'settings_backup', 'builtin_tool_compress', 'pipe_file_compress', 'visibility_rule', 'wrapper_booking', 'emit_safety_gate', 'fixtures', 'large_output_policy', 'carry_result_shrink', 'carry_block_shrink', 'shell_noise', 'shown_lines', 'compression_verify', 'cache_ttl_policy', 'hook_fastpath', 'path_privacy', 'milestone_compact_shadow', 'milestone_compact_checklist', 'prefix_defer', 'instruction_audit', 'prefix_instruction_levers', 'skill_listing_policy', 'skill_listing_lock', 'skill_listing_classify', 'skill_listing_settings', 'skill_listing_apply', 'mcp_cache_stability', 'price_ratios', 'task_boundary_guard', 'attachment_guard', 'postcompact_note', 'postcompact_restore', 'postcompact_savings', 'postcompact_reread', 'postcompact_reread_savings', 'postcompact_reread_steer', 'cache_ttl_cohorts', 'cache_ttl_launch',
    # Added by speed architecture (durable bg queue, fast state markers, canonical extracted hook modules).
    'hook_bg_queue', 'hook_checkpoint_fast', 'hook_config_cache', 'hook_context', 'hook_continuity',
    'hook_dynamic_compact', 'hook_fast_reset', 'hook_lifecycle', 'hook_lifecycle_fast',
    'hook_posttool_fast', 'hook_quality', 'hook_quality_fast', 'hook_quality_score', 'hook_read_fast', 'hook_state_markers',
    'install_pointer',
))

class SourceOnly(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    def __init__(self, root):
        self.root=Path(root)
        self.digests={}
    def find_spec(self, fullname, path=None, target=None):
        if fullname not in ALLOWED_MODULES:
            if fullname.split('.')[0] in REPO_MODULES:
                raise ImportError('repo module outside Devin payload')
            return None
        candidate=self.root/(fullname+'.py')
        try:info=candidate.lstat()
        except FileNotFoundError as exc:raise ImportError('manifested payload source missing: '+str(candidate)) from exc
        if not stat.S_ISREG(info.st_mode):raise ImportError('regular payload source required')
        return importlib.util.spec_from_file_location(fullname,candidate,loader=self)
    def create_module(self,spec):return None
    def exec_module(self,module):
        source=Path(module.__spec__.origin)
        fd=os.open(source,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
        try:
            info=os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.geteuid() or info.st_nlink!=1 or info.st_mode&0o077:
                raise ImportError('private regular payload source required')
            chunks=[];remaining=8*1024*1024+1
            while remaining:
                chunk=os.read(fd,min(65536,remaining))
                if not chunk:break
                chunks.append(chunk);remaining-=len(chunk)
            content=b''.join(chunks)
            if len(content)>8*1024*1024:raise ImportError('payload source exceeds bound')
        finally:os.close(fd)
        if hashlib.sha256(content).hexdigest()!=self.digests.get(str(source)):
            raise ImportError('payload source differs from install manifest: '+str(source))
        exec(compile(content,str(source),'exec'),module.__dict__)

def activate(root):
    root=Path(root).resolve()
    # Imported payload entrypoints activate again; do not evict in-progress modules.
    for active in sys.meta_path:
        if getattr(active,'_devin_source_root',None)==root:
            return
    finder=SourceOnly(root)
    finder._devin_source_root=root
    manifest=root.parent/'install.json'
    fd=os.open(manifest,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    try:
        info=os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid!=os.geteuid()
                or info.st_nlink!=1 or info.st_mode&0o077 or info.st_size>65536):
            raise ImportError('private bounded install manifest required')
        with os.fdopen(fd,'rb',closefd=False) as stream:
            content=stream.read(65537)
    finally:os.close(fd)
    if len(content)>65536:raise ImportError('install manifest exceeds bound')
    record=json.loads(content)
    if not isinstance(record,dict) or record.get('owner')!='devin-output-filter-v1':
        raise ImportError('invalid install manifest')
    digests=record.get('files')
    if not isinstance(digests,dict):raise ImportError('invalid install manifest files')
    expected={str(root/name) for name in PAYLOAD}
    if not expected.issubset(digests):raise ImportError('missing payload commitments')
    if any(not isinstance(digests[name],str) or len(digests[name])!=64
           or any(ch not in '0123456789abcdef' for ch in digests[name]) for name in expected):
        raise ImportError('invalid payload digest')
    finder.digests={name:digests[name] for name in expected}
    # Remove root, ancestor and descendant routes, including current-directory and symlink aliases.
    # This is an activation-time boundary, not control over later path mutations.
    retained=[]
    for entry in sys.path:
        if not isinstance(entry,str):continue
        try:
            candidate=Path(entry or os.getcwd()).resolve()
            if root==candidate or root.is_relative_to(candidate) or candidate.is_relative_to(root):continue
        except (OSError,RuntimeError,ValueError):
            continue
        retained.append(entry)
    sys.path[:]=retained
    for name in tuple(sys.modules):
        if name.split('.')[0] in REPO_MODULES:
            sys.modules.pop(name,None)
    sys.meta_path.insert(0,finder)
