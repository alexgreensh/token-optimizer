#!/usr/bin/env python3
"""Single-pass observer for scripts/oracle_attachments_other.py.

Decomposes:
  1. All `attachment` rows into 16 closed-set (class, source) buckets plus a
     closed-set `by_known_attachment_type` breakdown, tracking exact-hash
     repeats (within-epoch and cross-epoch), later-turn usage vs unused,
     base64 media inflation prevention, and non-context telemetry exclusion.
  2. The remaining "other" carry residual into 8 disjoint, exact-summing named
     causes grounded in API usage deltas and observed transcript events.

Strictly in-memory and aggregates-only: never persists or emits raw file paths,
attachment text, prompt strings, or unrecognized type names.
Compatible with Python 3.9 and `python3 -I -S -B`.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
import json
from pathlib import Path
import re
import sys
from typing import Any, Optional

_SCRIPTS_DIR = Path(__file__).resolve().parent

try:
    from scripts import bench_replay as _replay
    from scripts import oracle_savings_hunt_parts as _hunt
    from scripts import oracle_workload_billing as _billing
    from scripts import oracle_workload_parse as _parse
except ImportError:
    if str(_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(_SCRIPTS_DIR))
    import bench_replay as _replay
    import oracle_savings_hunt_parts as _hunt
    import oracle_workload_billing as _billing
    import oracle_workload_parse as _parse

MULT_FRESH = _hunt.MULT_FRESH
MULT_READ = _hunt.MULT_READ
MULT_WRITE_5M = _hunt.MULT_WRITE_5M
MULT_WRITE_1H = _hunt.MULT_WRITE_1H
MULT_OUTPUT = _hunt.MULT_OUTPUT

_ENVELOPE_BASE_TOKENS = 6
_MID_EPOCH_STEP_MIN_TOKENS = 200
_BASE64_BLOB_MIN_CHARS = 1024
_BASE64_RE = re.compile(r"^[A-Za-z0-9+/=\r\n]+$")

# 16 closed-set attachment classes mapped to (source, hunt_bucket_group, controllability, mechanism).
ATTACHMENT_CLASS_META: dict[str, tuple[str, str, str, str]] = {
    "file_edited_snapshot": (
        "host_file_watcher", "hunt_attachments", "to_config_or_recommendation",
        "exact_hash_repeat_watcher_hygiene",
    ),
    "file_ide_context": (
        "ide_bridge", "hunt_attachments", "to_config_or_recommendation",
        "disable_idle_ide_ctx_or_dedup",
    ),
    "file_at_mention": (
        "user_at_mention", "hunt_attachments", "to_config_or_recommendation",
        "avoid_repeat_at_mentions_read_cache",
    ),
    "file_post_compact": (
        "host_compaction", "hunt_attachments", "to_hook_controllable",
        "lean_restore_avoids_dup_files",
    ),
    "todo_and_task": (
        "host_task_system", "hunt_attachments", "to_config_or_recommendation",
        "prune_done_todos_dedup_injects",
    ),
    "deferred_tools_listing": (
        "host_tool_schema", "schema_attachments", "to_config_or_recommendation",
        "defer_unused_mcp_tool_search",
    ),
    "skill_listing_and_invoked": (
        "host_skill_loader", "schema_attachments", "to_config_or_recommendation",
        "trim_skill_list_archive_unused",
    ),
    "mcp_resource": (
        "mcp_server", "hunt_attachments", "to_config_or_recommendation",
        "on_demand_mcp_resource_reads",
    ),
    "hook_additional_context_to": (
        "token_optimizer_hook", "hook_attachments", "to_hook_controllable",
        "exact_epoch_to_context_dedup",
    ),
    "hook_additional_context_other": (
        "third_party_hook", "hook_attachments", "to_config_or_recommendation",
        "audit_dedup_third_party_hooks",
    ),
    "diagnostics": (
        "ide_or_linter", "hunt_attachments", "to_config_or_recommendation",
        "mute_repeat_ide_diagnostics",
    ),
    "plan_mode": (
        "host_plan_mode", "hunt_attachments", "to_config_or_recommendation",
        "exit_plan_mode_dedup_reminders",
    ),
    "memory_and_instructions": (
        "host_memory_loader", "hunt_attachments", "to_config_or_recommendation",
        "dedupe_inst_avoid_nested_reload",
    ),
    "image_and_media": (
        "user_or_host_media", "hunt_attachments", "to_config_or_recommendation",
        "dedup_images_compact_after_qa",
    ),
    "non_context_telemetry": (
        "host_telemetry", "ui_only_attachments", "non_context_zero_cost",
        "non_context_telemetry_excluded",
    ),
    "other_attachment": (
        "host_other", "hunt_attachments", "host_controlled_only",
        "exact_hash_repeat_floor_only",
    ),
}

ATTACHMENT_CLASSES: tuple[str, ...] = tuple(ATTACHMENT_CLASS_META.keys())

OTHER_SUBPARTS: tuple[str, ...] = (
    "unlogged_host_initial_prefix",
    "post_compaction_unlogged_restore",
    "orphan_and_server_tool_blocks",
    "opaque_thinking_usage_step",
    "mid_epoch_dynamic_tool_or_skill_load",
    "mid_epoch_unlogged_host_context",
    "tokenizer_and_framing_gap",
    "unattributed_other_residual",
)

OTHER_SUBPART_META: dict[str, tuple[str, str]] = {
    "unlogged_host_initial_prefix": (
        "to_config_or_recommendation",
        "setup_trims_claudemd_mcp_skills",
    ),
    "post_compaction_unlogged_restore": (
        "to_hook_controllable",
        "clean_restart_avoids_compacts",
    ),
    "orphan_and_server_tool_blocks": (
        "host_controlled_only",
        "server_tool_results_host_managed",
    ),
    "opaque_thinking_usage_step": (
        "to_config_or_recommendation",
        "effort_level_thinking_budget_audit",
    ),
    "mid_epoch_dynamic_tool_or_skill_load": (
        "to_config_or_recommendation",
        "prune_unused_mcp_and_skills",
    ),
    "mid_epoch_unlogged_host_context": (
        "to_config_or_recommendation",
        "ide_hook_hygiene_clean_restart",
    ),
    "tokenizer_and_framing_gap": (
        "non_context_zero_cost",
        "bpe_estimator_gap_not_reducible",
    ),
    "unattributed_other_residual": (
        "host_controlled_only",
        "unattributed_zero_ceiling",
    ),
}

# Closed-set mapping from known Claude Code / Codex `attachment.type` strings to (class, canonical_type_key).
_RAW_TYPE_TO_CLASS: dict[str, str] = {
    # File edited snapshots (host file watcher)
    "edited_text_file": "file_edited_snapshot",
    "changed_files": "file_edited_snapshot",
    "file_delta": "file_edited_snapshot",
    "external_file_edit": "file_edited_snapshot",
    "modified_file": "file_edited_snapshot",
    # IDE opened file / selection
    "opened_file_in_ide": "file_ide_context",
    "selected_lines_in_ide": "file_ide_context",
    "ide_selection": "file_ide_context",
    "ide_opened_file": "file_ide_context",
    "ide_at_mention": "file_ide_context",
    "ide_context": "file_ide_context",
    # @-mention / attached files
    "file": "file_at_mention",
    "at_mention": "file_at_mention",
    "directory": "file_at_mention",
    "already_read_file": "file_at_mention",
    "pasted_text": "file_at_mention",
    "notebook": "file_at_mention",
    "colab_notebook": "file_at_mention",
    # Post-compaction restored files
    "compact_file_reference": "file_post_compact",
    "post_compact_file": "file_post_compact",
    "restored_file": "file_post_compact",
    # Todo / task lists & async task notifications
    "todo": "todo_and_task",
    "todo_reminder": "todo_and_task",
    "todo_list": "todo_and_task",
    "task_reminder": "todo_and_task",
    "task_status": "todo_and_task",
    "task_progress": "todo_and_task",
    "tasks": "todo_and_task",
    "queued_command": "todo_and_task",
    "background_task": "todo_and_task",
    "task_notification": "todo_and_task",
    "teammate_mailbox": "todo_and_task",
    "team_context": "todo_and_task",
    "ultraplan_session": "todo_and_task",
    # Deferred tools / MCP instructions / agents
    "deferred_tools_delta": "deferred_tools_listing",
    "deferred_tools": "deferred_tools_listing",
    "available_tools": "deferred_tools_listing",
    "tool_listing": "deferred_tools_listing",
    "agent_listing_delta": "deferred_tools_listing",
    "mcp_instructions_delta": "deferred_tools_listing",
    # Skills
    "skill_listing": "skill_listing_and_invoked",
    "invoked_skills": "skill_listing_and_invoked",
    "dynamic_skill": "skill_listing_and_invoked",
    "skill_discovery": "skill_listing_and_invoked",
    "command_permissions": "skill_listing_and_invoked",
    "slash_command": "skill_listing_and_invoked",
    # MCP resources
    "mcp_resource": "mcp_resource",
    "mcp_resource_update": "mcp_resource",
    "mcp_prompt": "mcp_resource",
    "resource": "mcp_resource",
    # Hook additionalContext / responses
    "hook_additional_context": "hook_additional_context_other",
    "hook_blocking_error": "hook_additional_context_other",
    "hook_non_blocking_error": "hook_additional_context_other",
    "async_hook_response": "hook_additional_context_other",
    # Diagnostics
    "diagnostics": "diagnostics",
    "new_diagnostics": "diagnostics",
    "ide_diagnostics": "diagnostics",
    "lint_diagnostics": "diagnostics",
    "lsp_diagnostics": "diagnostics",
    # Plan mode
    "plan_mode": "plan_mode",
    "plan_mode_reentry": "plan_mode",
    "plan_mode_exit": "plan_mode",
    "verify_plan_reminder": "plan_mode",
    "plan_file_reference": "plan_mode",
    "ultraplan": "plan_mode",
    # Memory / instruction reloads
    "instructions": "memory_and_instructions",
    "nested_memory": "memory_and_instructions",
    "claude_md": "memory_and_instructions",
    "agents_md": "memory_and_instructions",
    "memory": "memory_and_instructions",
    "ultramemory": "memory_and_instructions",
    "relevant_memories": "memory_and_instructions",
    "session_memory": "memory_and_instructions",
    "auto_memory": "memory_and_instructions",
    "memory_reload": "memory_and_instructions",
    "output_style": "memory_and_instructions",
    "critical_system_reminder": "memory_and_instructions",
    "date_change": "memory_and_instructions",
    "directory_instructions": "memory_and_instructions",
    # Images / media
    "image": "image_and_media",
    "edited_image_file": "image_and_media",
    "pdf": "image_and_media",
    "document": "image_and_media",
    "screenshot": "image_and_media",
    # Non-context / UI-only telemetry attachments
    "hook_system_message": "non_context_telemetry",
    "hook_progress": "non_context_telemetry",
    "hook_cancelled": "non_context_telemetry",
    "hook_permission_decision": "non_context_telemetry",
    "hook_stopped_continuation": "non_context_telemetry",
    "hook_success": "non_context_telemetry",
    "token_usage": "non_context_telemetry",
    "budget_usd": "non_context_telemetry",
    "rate_limit": "non_context_telemetry",
    "status_line": "non_context_telemetry",
    "structured_output": "non_context_telemetry",
    "companion_intro": "non_context_telemetry",
}

KNOWN_ATTACHMENT_TYPES: tuple[str, ...] = tuple(sorted(_RAW_TYPE_TO_CLASS.keys())) + ("unrecognized_type",)

_SERVER_OR_EXTRA_BLOCK_TYPES: frozenset[str] = frozenset({
    "server_tool_use",
    "web_search_tool_result",
    "web_fetch_tool_result",
    "mcp_tool_use",
    "mcp_tool_result",
    "code_execution_tool_result",
    "tool_reference",
    "search_result",
})


def _looks_like_base64_blob(text: str) -> bool:
    if not isinstance(text, str):
        return False
    if text.startswith("data:image/") and ";base64," in text[:64]:
        return True
    if len(text) < _BASE64_BLOB_MIN_CHARS:
        return False
    sample = text[:2048].strip()
    return bool(sample) and " " not in sample and bool(_BASE64_RE.fullmatch(sample))


def _extract_attachment_text_and_media(obj: Any) -> tuple[str, int, int, int]:
    """Recursively render attachment payload while pricing media/base64 as vision tokens.

    Returns (text_only, media_tokens, media_blocks, prevented_base64_tokens).
    """
    text_parts: list[str] = []
    media_tok = 0
    media_cnt = 0
    prevented_b64_tok = 0

    def _walk(val: Any, key_hint: str = "") -> None:
        nonlocal media_tok, media_cnt, prevented_b64_tok
        if val is None or isinstance(val, bool):
            return
        if isinstance(val, str):
            if key_hint in ("base64", "data") and _looks_like_base64_blob(val):
                prevented_b64_tok += _replay.estimate(val)
                media_tok += _hunt.DEFAULT_IMAGE_TOKENS
                media_cnt += 1
                return
            if _looks_like_base64_blob(val):
                prevented_b64_tok += _replay.estimate(val)
                media_tok += _hunt.DEFAULT_IMAGE_TOKENS
                media_cnt += 1
                return
            if val.strip():
                text_parts.append(val)
            return
        if isinstance(val, (int, float)):
            return
        if isinstance(val, list):
            for item in val:
                _walk(item, key_hint)
            return
        if isinstance(val, dict):
            if _hunt._is_media_block(val):
                src = val.get("source") if isinstance(val.get("source"), dict) else {}
                raw_data = src.get("data") or val.get("data") or val.get("base64")
                if isinstance(raw_data, str) and len(raw_data) >= 256:
                    prevented_b64_tok += _replay.estimate(raw_data)
                media_tok += _hunt._estimate_image_block_tokens(val)
                media_cnt += 1
                return
            if val.get("type") == "image" and isinstance(val.get("file"), dict):
                fobj = val["file"]
                b64 = fobj.get("base64") or fobj.get("data")
                if isinstance(b64, str) and len(b64) >= 256:
                    prevented_b64_tok += _replay.estimate(b64)
                media_tok += _hunt._estimate_image_block_tokens(fobj)
                media_cnt += 1
                return
            for k, v in val.items():
                if k in ("type", "isInitial", "hookEvent", "hookName", "command", "toolUseID"):
                    continue
                _walk(v, str(k).lower())

    _walk(obj)
    return "\n".join(text_parts), media_tok, media_cnt, prevented_b64_tok


def _classify_attachment_raw(
    atype: str,
    attachment: dict[str, Any],
    text: str,
    media_cnt: int,
) -> tuple[str, str, bool]:
    """Return (att_class, closed_raw_type, is_hunt_attachments_bucket).

    `is_hunt_attachments_bucket` is True for rows that landed in `attachments`
    in `scripts/oracle_savings_hunt.py` (16.21% of bill), so we can reconcile
    both all-attachments and the exact hunt-agg `attachments` slice.
    """
    low = (atype or "").strip().lower()
    raw_key = low if low in _RAW_TYPE_TO_CLASS else "unrecognized_type"

    is_schema = low in _hunt._SCHEMA_ATTACHMENT_FIELDS or low == "instructions"
    is_ui_hook = low == "hook_system_message"
    is_hook_branch = low in _hunt._HOOK_ATTACHMENT_TYPES or bool(attachment.get("hookEvent"))
    is_hunt_att = not (is_schema or is_ui_hook or is_hook_branch)

    # Check non-context telemetry first.
    if low == "hook_success":
        # hook_success logs stdout/stderr; only context-bearing if explicit content/output field set.
        if not (attachment.get("content") or attachment.get("message") or attachment.get("output")):
            return "non_context_telemetry", raw_key, False
    if low in _RAW_TYPE_TO_CLASS:
        cls = _RAW_TYPE_TO_CLASS[low]
        if cls == "hook_additional_context_other" and _hunt._is_to_injected(text):
            cls = "hook_additional_context_to"
        if cls == "non_context_telemetry":
            return cls, raw_key, is_hunt_att
        if media_cnt > 0 and not text.strip():
            return "image_and_media", raw_key, is_hunt_att
        return cls, raw_key, is_hunt_att

    # Heuristic fallback for unrecognized attachment.type names (never emits raw name!).
    if media_cnt > 0 and not text.strip():
        return "image_and_media", "unrecognized_type", is_hunt_att
    if is_hook_branch:
        cls = "hook_additional_context_to" if _hunt._is_to_injected(text) else "hook_additional_context_other"
        return cls, "unrecognized_type", is_hunt_att
    if any(k in low for k in ("memory", "claude_md", "agents_md", "instruction")):
        return "memory_and_instructions", "unrecognized_type", is_hunt_att
    if any(k in low for k in ("edited", "changed_file", "file_delta", "modified_file")):
        return "file_edited_snapshot", "unrecognized_type", is_hunt_att
    if any(k in low for k in ("ide_", "_in_ide", "selection", "opened_file")):
        return "file_ide_context", "unrecognized_type", is_hunt_att
    if any(k in low for k in ("compact", "restored_file")):
        return "file_post_compact", "unrecognized_type", is_hunt_att
    if any(k in low for k in ("file", "mention", "directory", "notebook", "paste")):
        return "file_at_mention", "unrecognized_type", is_hunt_att
    if any(k in low for k in ("todo", "task", "queued", "team")):
        return "todo_and_task", "unrecognized_type", is_hunt_att
    if any(k in low for k in ("diagnostic", "lint", "lsp")):
        return "diagnostics", "unrecognized_type", is_hunt_att
    if "plan" in low:
        return "plan_mode", "unrecognized_type", is_hunt_att
    if any(k in low for k in ("skill", "slash_command")):
        return "skill_listing_and_invoked", "unrecognized_type", is_hunt_att
    if any(k in low for k in ("deferred", "tool_list", "agent_list")):
        return "deferred_tools_listing", "unrecognized_type", is_hunt_att
    if any(k in low for k in ("mcp", "resource")):
        return "mcp_resource", "unrecognized_type", is_hunt_att
    if any(k in low for k in ("image", "pdf", "screenshot", "document")):
        return "image_and_media", "unrecognized_type", is_hunt_att
    if any(k in low for k in ("token_usage", "budget", "progress", "status", "rate_limit", "cancelled")):
        return "non_context_telemetry", "unrecognized_type", is_hunt_att
    return "other_attachment", "unrecognized_type", is_hunt_att


@dataclass
class AttachmentEvent:
    att_class: str
    raw_type_key: str
    is_hunt_attachments_bucket: bool
    arrival_req_idx: int
    epoch_full: int
    tokens: int
    raw_uncorrected_tokens: int
    content_hash: str
    is_exact_repeat_in_epoch: bool
    is_cross_epoch_repeat: bool
    hint_idents: frozenset[str] = field(default_factory=frozenset)
    hint_paths: frozenset[str] = field(default_factory=frozenset)
    hint_chunks: tuple[str, ...] = ()
    used_in_later_turn: bool = False
    turns_carried: int = 0
    arrival_mult: float = MULT_WRITE_1H
    carry_mults: list[float] = field(default_factory=list)


@dataclass
class DeepRequestSnapshot:
    req_index: int
    runtime: str
    epoch_full: int
    has_usage: bool
    full_input: int
    cache_read: int
    cache_write_5m: int
    cache_write_1h: int
    fresh_input: int
    output: int
    direct_buckets: dict[str, int]
    att_class_carried: dict[str, int]
    orphan_server_tok: int
    had_opaque_since_prev: bool
    opaque_bytes_since_prev: int
    had_tool_or_skill_load_since_prev: bool
    ref_units: float


class AttachmentDeepObserver:
    """Single-pass observer extending HuntSessionObserver semantics with full attachment & other signals."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._hunt_obs = _hunt.HuntSessionObserver(path)
        self.is_subagent = self._hunt_obs.is_subagent
        self.attachments: list[AttachmentEvent] = []
        self.snapshots: dict[int, DeepRequestSnapshot] = {}
        self.turn_traces = self._hunt_obs.turn_traces

        self.unrecognized_type_hashes: set[str] = set()
        self.base64_inflation_prevented_tokens: int = 0
        self.telemetry_excluded_raw_tokens: int = 0
        self.telemetry_excluded_events: int = 0

        self._att_class_carried: dict[str, int] = {k: 0 for k in ATTACHMENT_CLASSES}
        self._epoch_att_hashes: dict[str, set[str]] = {}
        self._session_att_hashes: dict[str, set[str]] = {}
        self._epoch_full: int = 0
        self._cur_req_idx: int = -1

        self._known_tool_use_ids: set[str] = set()
        self._orphan_server_carried: int = 0
        self._had_opaque_since_prev: bool = False
        self._opaque_bytes_since_prev: int = 0
        self._next_req_opaque: bool = False
        self._next_req_opaque_bytes: int = 0
        self._had_tool_or_skill_load_since_prev: bool = False

    def on_boundary(self, btype: str, epoch_full: int, epoch_any: int) -> None:
        self._hunt_obs.on_boundary(btype, epoch_full, epoch_any)
        if btype == "full_compaction":
            self._epoch_full = epoch_full
            for k in ATTACHMENT_CLASSES:
                if k not in ("deferred_tools_listing", "skill_listing_and_invoked"):
                    self._att_class_carried[k] = 0
            self._epoch_att_hashes.clear()
            self._orphan_server_carried = 0

    def on_tool_start(
        self,
        host: str,
        key: str,
        name: str,
        args: dict[str, Any],
        batch_id: int,
        row: dict[str, Any],
    ) -> None:
        self._known_tool_use_ids.add(key)
        if name in ("ToolSearch", "Skill") or name.startswith("mcp__"):
            self._had_tool_or_skill_load_since_prev = True

    def on_tool_result(
        self,
        host: str,
        key: str,
        call: Any,
        raw: str,
        rec_call: Any,
        batch_id: int,
        row: dict[str, Any],
    ) -> None:
        self._hunt_obs.on_tool_result(host, key, call, raw, rec_call, batch_id, row)

    def _record_attachment_row(self, a: dict[str, Any]) -> None:
        atype = str(a.get("type") or "")
        raw_body = a.get("content") or a.get("text") or a.get("files") or a.get("diagnostics") or a
        raw_uncorrected_tok = _replay.estimate(_replay.render(raw_body))

        txt, media_tok, media_cnt, prevented_b64 = _extract_attachment_text_and_media(a)
        if prevented_b64 > 0:
            self.base64_inflation_prevented_tokens += prevented_b64

        att_cls, raw_key, is_hunt_att = _classify_attachment_raw(atype, a, txt, media_cnt)
        if raw_key == "unrecognized_type" and atype.strip():
            self.unrecognized_type_hashes.add(_hunt.sha16("raw_att_type:" + atype.strip().lower()))

        if att_cls == "non_context_telemetry":
            self.telemetry_excluded_events += 1
            self.telemetry_excluded_raw_tokens += raw_uncorrected_tok
            # Still record zero-token event so telemetry counts appear explicitly.
            self.attachments.append(AttachmentEvent(
                att_class=att_cls,
                raw_type_key=raw_key,
                is_hunt_attachments_bucket=is_hunt_att,
                arrival_req_idx=self._cur_req_idx + 1,
                epoch_full=self._epoch_full,
                tokens=0,
                raw_uncorrected_tokens=raw_uncorrected_tok,
                content_hash=_hunt.sha16(att_cls + ":" + raw_key),
                is_exact_repeat_in_epoch=False,
                is_cross_epoch_repeat=False,
            ))
            return

        tok = (_replay.estimate(txt) if txt.strip() else 0) + media_tok
        if tok <= 0:
            return

        norm_key = txt.strip() if txt.strip() else f"media:{att_cls}:{media_cnt}:{media_tok}"
        chash = _hunt.sha16(norm_key)
        ep_set = self._epoch_att_hashes.setdefault(att_cls, set())
        sess_set = self._session_att_hashes.setdefault(att_cls, set())
        is_ep_repeat = chash in ep_set
        is_cross_repeat = (not is_ep_repeat) and (chash in sess_set)
        ep_set.add(chash)
        sess_set.add(chash)

        # Schema attachments dedup in HuntSessionObserver; non-schema accumulate.
        if att_cls in ("deferred_tools_listing", "skill_listing_and_invoked") and is_ep_repeat:
            pass
        else:
            self._att_class_carried[att_cls] += tok

        idents, chunks = _hunt.extract_distinctive_markers(txt, max_idents=48, max_chunks=20)
        paths = frozenset(_hunt.extract_file_paths_hashed(txt))
        self.attachments.append(AttachmentEvent(
            att_class=att_cls,
            raw_type_key=raw_key,
            is_hunt_attachments_bucket=is_hunt_att,
            arrival_req_idx=self._cur_req_idx + 1,
            epoch_full=self._epoch_full,
            tokens=tok,
            raw_uncorrected_tokens=raw_uncorrected_tok,
            content_hash=chash,
            is_exact_repeat_in_epoch=is_ep_repeat,
            is_cross_epoch_repeat=is_cross_repeat,
            hint_idents=idents,
            hint_paths=paths,
            hint_chunks=chunks,
        ))

    def on_row(self, row: dict[str, Any], raw_line: str, line_no: int, session_cwd: str) -> None:
        self._hunt_obs.on_row(row, raw_line, line_no, session_cwd)
        self.is_subagent = self._hunt_obs.is_subagent
        rtype = row.get("type")

        if rtype == "attachment" and isinstance(row.get("attachment"), dict):
            self._record_attachment_row(row["attachment"])
            return

        # Detect opaque thinking and server/orphan tool blocks that explain "other" step-ups.
        if rtype == "assistant" and isinstance(row.get("message"), dict):
            acontent = row["message"].get("content")
            if isinstance(acontent, list):
                for blk in acontent:
                    if not isinstance(blk, dict):
                        continue
                    bkind = blk.get("type")
                    if bkind == "redacted_thinking":
                        raw_d = blk.get("data") or ""
                        self._next_req_opaque = True
                        self._next_req_opaque_bytes += len(str(raw_d).encode("utf-8", errors="replace"))
                    elif bkind in _SERVER_OR_EXTRA_BLOCK_TYPES:
                        self._orphan_server_carried += _replay.estimate(_replay.render(blk))
        elif rtype == "user" and isinstance(row.get("message"), dict):
            ucontent = row["message"].get("content")
            if isinstance(ucontent, list):
                for blk in ucontent:
                    if not isinstance(blk, dict):
                        continue
                    bkind = blk.get("type")
                    if bkind == "tool_result":
                        tid = blk.get("tool_use_id")
                        if not isinstance(tid, str) or tid not in self._known_tool_use_ids:
                            self._orphan_server_carried += _replay.estimate(_replay.render(blk.get("content", "")))
                    elif bkind in _SERVER_OR_EXTRA_BLOCK_TYPES:
                        self._orphan_server_carried += _replay.estimate(_replay.render(blk))
        elif rtype == "response_item" and isinstance(row.get("payload"), dict):
            payload = row["payload"]
            if payload.get("type") == "reasoning" and payload.get("encrypted_content"):
                raw_e = str(payload.get("encrypted_content") or "")
                self._had_opaque_since_prev = True
                self._opaque_bytes_since_prev += len(raw_e.encode("utf-8", errors="replace"))

    def on_request_created(self, rec: _billing.RequestRecord, row: dict[str, Any], pending: dict[str, Any]) -> None:
        self._hunt_obs.on_request_created(rec, row, pending)
        self._cur_req_idx = rec.req_index
        self._epoch_full = rec.epoch_full
        hsnap = self._hunt_obs.snapshots[rec.req_index]
        ref_u = (
            rec.fresh_input * MULT_FRESH
            + rec.cache_read * MULT_READ
            + rec.cache_write_5m * MULT_WRITE_5M
            + rec.cache_write_1h * MULT_WRITE_1H
            + rec.output * MULT_OUTPUT
        )
        self.snapshots[rec.req_index] = DeepRequestSnapshot(
            req_index=rec.req_index,
            runtime=rec.runtime,
            epoch_full=rec.epoch_full,
            has_usage=rec.has_usage,
            full_input=rec.full_input,
            cache_read=rec.cache_read,
            cache_write_5m=rec.cache_write_5m,
            cache_write_1h=rec.cache_write_1h,
            fresh_input=rec.fresh_input,
            output=rec.output,
            direct_buckets=dict(hsnap.direct_buckets),
            att_class_carried=dict(self._att_class_carried),
            orphan_server_tok=self._orphan_server_carried,
            had_opaque_since_prev=self._had_opaque_since_prev,
            opaque_bytes_since_prev=self._opaque_bytes_since_prev,
            had_tool_or_skill_load_since_prev=self._had_tool_or_skill_load_since_prev,
            ref_units=ref_u,
        )
        self._had_opaque_since_prev = self._next_req_opaque
        self._opaque_bytes_since_prev = self._next_req_opaque_bytes
        self._next_req_opaque = False
        self._next_req_opaque_bytes = 0
        self._had_tool_or_skill_load_since_prev = False

    def on_request_updated(self, rec: _billing.RequestRecord, row: dict[str, Any], pending: dict[str, Any]) -> None:
        self._hunt_obs.on_request_updated(rec, row, pending)
        snap = self.snapshots.get(rec.req_index)
        if snap is None:
            self.on_request_created(rec, row, pending)
            return
        snap.has_usage = rec.has_usage
        snap.full_input = rec.full_input
        snap.cache_read = rec.cache_read
        snap.cache_write_5m = rec.cache_write_5m
        snap.cache_write_1h = rec.cache_write_1h
        snap.fresh_input = rec.fresh_input
        snap.output = rec.output
        snap.ref_units = (
            rec.fresh_input * MULT_FRESH
            + rec.cache_read * MULT_READ
            + rec.cache_write_5m * MULT_WRITE_5M
            + rec.cache_write_1h * MULT_WRITE_1H
            + rec.output * MULT_OUTPUT
        )


def req_arrival_mult(snap: DeepRequestSnapshot) -> float:
    cw = snap.cache_write_5m + snap.cache_write_1h
    if cw > 0:
        return (snap.cache_write_1h * MULT_WRITE_1H + snap.cache_write_5m * MULT_WRITE_5M) / float(cw)
    return MULT_FRESH


def req_carry_mult(snap: DeepRequestSnapshot) -> float:
    cw = snap.cache_write_5m + snap.cache_write_1h
    if snap.cache_read == 0 and cw > 0:
        return (snap.cache_write_1h * MULT_WRITE_1H + snap.cache_write_5m * MULT_WRITE_5M) / float(cw)
    return MULT_READ


def evaluate_attachment_usage(
    obs: AttachmentDeepObserver,
    usage_snaps: list[DeepRequestSnapshot],
) -> None:
    """Resolve arrival/carry multipliers and later-turn reuse for every attachment event."""
    if not usage_snaps:
        return
    req_pos = {s.req_index: idx for idx, s in enumerate(usage_snaps)}

    def _first_pos(req_idx: int) -> Optional[int]:
        if req_idx in req_pos:
            return req_pos[req_idx]
        for idx, s in enumerate(usage_snaps):
            if s.req_index >= req_idx:
                return idx
        return None

    traces = [obs.turn_traces.get(s.req_index) for s in usage_snaps]

    for att in obs.attachments:
        if att.tokens <= 0:
            continue
        arr_pos = _first_pos(att.arrival_req_idx)
        if arr_pos is None:
            continue
        arr_snap = usage_snaps[arr_pos]
        att.arrival_mult = req_arrival_mult(arr_snap)
        epoch = arr_snap.epoch_full
        later = [
            i for i in range(arr_pos + 1, len(usage_snaps))
            if usage_snaps[i].epoch_full == epoch
        ]
        att.turns_carried = len(later)
        att.carry_mults = [req_carry_mult(usage_snaps[i]) for i in later]

        # Check whether arrival or any later turn in the same epoch references this attachment.
        for pos in [arr_pos] + later:
            tr = traces[pos]
            if not tr:
                continue
            if att.hint_paths and (tr.file_path_hashes & att.hint_paths):
                att.used_in_later_turn = True
                break
            txt = tr.searchable_text
            if txt and (
                (att.hint_idents and any(ident in txt for ident in att.hint_idents))
                or (att.hint_chunks and any(chunk in txt for chunk in att.hint_chunks))
            ):
                att.used_in_later_turn = True
                break


def decompose_other_for_session(
    usage_snaps: list[DeepRequestSnapshot],
) -> tuple[Counter, int]:
    """Decompose legacy `other` carry residual into 8 strictly disjoint named causes.

    Invariant: sum(parts.values()) == legacy_other_total_tokens.
    """
    parts: Counter = Counter()
    legacy_other_total = 0

    cur_epoch: Optional[int] = None
    hunt_epoch: Optional[int] = None
    hunt_epoch_inherited = 0
    epoch_init_gap = 0
    epoch_unlogged_init = 0
    epoch_unlogged_post_compact = 0
    epoch_accum_orphan = 0
    epoch_accum_opaque = 0
    epoch_accum_dyn_load = 0
    epoch_accum_mid_host = 0
    epoch_accum_tok_gap = 0

    prev_snap: Optional[DeepRequestSnapshot] = None
    prev_direct_sum = 0
    prev_orphan = 0

    for snap in usage_snaps:
        direct_sum = sum(snap.direct_buckets.values())
        is_new_epoch = cur_epoch is None or snap.epoch_full != cur_epoch

        if is_new_epoch:
            cur_epoch = snap.epoch_full
            epoch_init_gap = max(0, snap.full_input - direct_sum)
            epoch_unlogged_init = 0
            epoch_unlogged_post_compact = 0
            epoch_accum_orphan = max(0, snap.orphan_server_tok)
            epoch_accum_opaque = 0
            epoch_accum_dyn_load = 0
            epoch_accum_mid_host = 0
            epoch_accum_tok_gap = 0
            prev_snap = snap
            prev_direct_sum = direct_sum
            prev_orphan = snap.orphan_server_tok
        else:
            assert prev_snap is not None
            actual_delta = snap.full_input - prev_snap.full_input
            obs_delta = direct_sum - prev_direct_sum
            orphan_delta = max(0, snap.orphan_server_tok - prev_orphan)
            epoch_accum_orphan += orphan_delta
            unexplained_delta = max(0, actual_delta - max(0, obs_delta) - orphan_delta)

            if unexplained_delta > 0:
                if snap.had_opaque_since_prev:
                    epoch_accum_opaque += unexplained_delta
                elif snap.had_tool_or_skill_load_since_prev and unexplained_delta >= _MID_EPOCH_STEP_MIN_TOKENS:
                    epoch_accum_dyn_load += unexplained_delta
                elif unexplained_delta >= _MID_EPOCH_STEP_MIN_TOKENS and unexplained_delta > max(200, int(0.35 * max(0, obs_delta))):
                    epoch_accum_mid_host += unexplained_delta
                else:
                    epoch_accum_tok_gap += unexplained_delta

            prev_snap = snap
            prev_direct_sum = direct_sum
            prev_orphan = snap.orphan_server_tok

        # Match oracle_savings_hunt.py's exact legacy `other` definition for cr > 0 requests.
        cr = snap.cache_read
        if cr <= 0:
            continue

        if hunt_epoch is None or snap.epoch_full != hunt_epoch:
            hunt_epoch = snap.epoch_full
            hunt_epoch_inherited = max(0, cr - direct_sum)
            unlogged_written = max(0, epoch_init_gap - hunt_epoch_inherited)
            epoch_unlogged_init = unlogged_written if snap.epoch_full == 0 else 0
            epoch_unlogged_post_compact = unlogged_written if snap.epoch_full > 0 else 0

        est_tot = direct_sum + hunt_epoch_inherited
        if cr <= est_tot:
            continue

        rem = cr - est_tot
        legacy_other_total += rem

        # Allocate `rem` greedily in deterministic causal order so sum == rem exactly!
        left = rem
        alloc_order = (
            ("unlogged_host_initial_prefix", epoch_unlogged_init),
            ("post_compaction_unlogged_restore", epoch_unlogged_post_compact),
            ("orphan_and_server_tool_blocks", epoch_accum_orphan),
            ("opaque_thinking_usage_step", epoch_accum_opaque),
            ("mid_epoch_dynamic_tool_or_skill_load", epoch_accum_dyn_load),
            ("mid_epoch_unlogged_host_context", epoch_accum_mid_host),
            ("tokenizer_and_framing_gap", epoch_accum_tok_gap),
        )
        for name, avail in alloc_order:
            if left <= 0:
                break
            take = min(left, max(0, int(avail)))
            if take > 0:
                parts[name] += take
                left -= take
        if left > 0:
            parts["unattributed_other_residual"] += left

    return parts, legacy_other_total
