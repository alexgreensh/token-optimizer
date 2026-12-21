#!/usr/bin/env python3
"""Reviewed attachment-type category allowlist and automatic-reducibility policy.

Shared by `scripts/oracle_attachments_other_parts.py` and
`scripts/oracle_attachments_other.py`. Strictly Python 3.9+ stdlib only
(`python3 -I -S -B` compatible).

Design invariants:
  1. Every attachment type in `REVIEWED_ATTACHMENT_CATALOG` has a reviewed
     `(att_class, auto_reducible_policy)` pair.
  2. Any attachment type NOT in the reviewed allowlist lands in
     `("other_attachment", "unrecognized_type", "unknown_zero_credit")` and
     receives STRICTLY ZERO savings credit (`auto_reducible_units == 0.0`,
     `zero_loss_ceiling_units == 0.0`). It is NEVER redistributed into a
     known class's savings credit.
  3. Automatic reducibility is strictly limited to three zero-loss mechanisms:
       - `byte_identical_resend`: exact raw attachment payload bytes resent in
         the same visible epoch without intervening compaction.
       - `exact_hash_repeat`: exact normalized content hash repeated within
         the same visible epoch.
       - `stale_reminder`: reminder-type attachment repeated in the same epoch
         OR unreferenced in arrival and all later turns of the same epoch.
     Security messages, errors, permissions, user commands, live task/agent
     notifications, and non-context telemetry have policy `never_auto_reduce`.
"""

from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any, Mapping, Optional

POLICY_EXACT_HASH_REPEAT = "exact_hash_repeat"
POLICY_STALE_REMINDER = "stale_reminder"
POLICY_BYTE_IDENTICAL_RESEND = "byte_identical_resend"
POLICY_NEVER_AUTO_REDUCE = "never_auto_reduce"
POLICY_UNKNOWN_ZERO_CREDIT = "unknown_zero_credit"

VALID_REDUCIBLE_POLICIES: frozenset[str] = frozenset({
    POLICY_EXACT_HASH_REPEAT,
    POLICY_STALE_REMINDER,
    POLICY_BYTE_IDENTICAL_RESEND,
    POLICY_NEVER_AUTO_REDUCE,
    POLICY_UNKNOWN_ZERO_CREDIT,
})

# Safe lowercase schema identifier check for opt-in `--name-all-types` auditing.
# Rejects paths, spaces, uppercase, secrets, UUIDs, and 3+ consecutive digits.
_SAFE_SCHEMA_TYPE_RE = re.compile(r"^[a-z][a-z0-9]*(?:_[a-z0-9]+){0,6}$")
_LONG_DIGIT_RUN_RE = re.compile(r"[0-9]{3,}")
_HEX_TOKEN_RE = re.compile(r"(?:^|_)[0-9a-f]{8,}(?:_|$)")

# Reviewed static allowlist: attachment.type -> (att_class, auto_reducible_policy).
# Covers Claude Code, Codex, and host attachment types across all 16 classes.
REVIEWED_ATTACHMENT_CATALOG: dict[str, tuple[str, str]] = {
    # --- File edited snapshots (host file watcher) ---
    "edited_text_file": ("file_edited_snapshot", POLICY_EXACT_HASH_REPEAT),
    "changed_files": ("file_edited_snapshot", POLICY_EXACT_HASH_REPEAT),
    "changed_file": ("file_edited_snapshot", POLICY_EXACT_HASH_REPEAT),
    "edited_file": ("file_edited_snapshot", POLICY_EXACT_HASH_REPEAT),
    "file_delta": ("file_edited_snapshot", POLICY_EXACT_HASH_REPEAT),
    "file_change": ("file_edited_snapshot", POLICY_EXACT_HASH_REPEAT),
    "external_file_edit": ("file_edited_snapshot", POLICY_EXACT_HASH_REPEAT),
    "external_edit": ("file_edited_snapshot", POLICY_EXACT_HASH_REPEAT),
    "modified_file": ("file_edited_snapshot", POLICY_EXACT_HASH_REPEAT),
    "file_snapshot": ("file_edited_snapshot", POLICY_EXACT_HASH_REPEAT),
    "file_unchanged": ("file_edited_snapshot", POLICY_EXACT_HASH_REPEAT),
    "file_watcher": ("file_edited_snapshot", POLICY_EXACT_HASH_REPEAT),
    "watched_file": ("file_edited_snapshot", POLICY_EXACT_HASH_REPEAT),

    # --- IDE opened file / selection / workspace ---
    "opened_file_in_ide": ("file_ide_context", POLICY_EXACT_HASH_REPEAT),
    "selected_lines_in_ide": ("file_ide_context", POLICY_EXACT_HASH_REPEAT),
    "ide_selection": ("file_ide_context", POLICY_EXACT_HASH_REPEAT),
    "ide_opened_file": ("file_ide_context", POLICY_EXACT_HASH_REPEAT),
    "ide_open_files": ("file_ide_context", POLICY_EXACT_HASH_REPEAT),
    "ide_active_file": ("file_ide_context", POLICY_EXACT_HASH_REPEAT),
    "ide_tabs": ("file_ide_context", POLICY_EXACT_HASH_REPEAT),
    "ide_at_mention": ("file_ide_context", POLICY_EXACT_HASH_REPEAT),
    "ide_context": ("file_ide_context", POLICY_EXACT_HASH_REPEAT),
    "ide_workspace": ("file_ide_context", POLICY_EXACT_HASH_REPEAT),
    "ide_diff": ("file_ide_context", POLICY_EXACT_HASH_REPEAT),
    "ide_terminal": ("file_ide_context", POLICY_EXACT_HASH_REPEAT),
    "editor_context": ("file_ide_context", POLICY_EXACT_HASH_REPEAT),

    # --- @-mention / attached files & user snippets ---
    "file": ("file_at_mention", POLICY_BYTE_IDENTICAL_RESEND),
    "at_mention": ("file_at_mention", POLICY_BYTE_IDENTICAL_RESEND),
    "at_mentioned_files": ("file_at_mention", POLICY_BYTE_IDENTICAL_RESEND),
    "directory": ("file_at_mention", POLICY_BYTE_IDENTICAL_RESEND),
    "already_read_file": ("file_at_mention", POLICY_EXACT_HASH_REPEAT),
    "already_read_files": ("file_at_mention", POLICY_EXACT_HASH_REPEAT),
    "file_reference": ("file_at_mention", POLICY_BYTE_IDENTICAL_RESEND),
    "read_file_reference": ("file_at_mention", POLICY_BYTE_IDENTICAL_RESEND),
    "file_content": ("file_at_mention", POLICY_BYTE_IDENTICAL_RESEND),
    "file_contents": ("file_at_mention", POLICY_BYTE_IDENTICAL_RESEND),
    "file_context": ("file_at_mention", POLICY_BYTE_IDENTICAL_RESEND),
    "file_snippet": ("file_at_mention", POLICY_BYTE_IDENTICAL_RESEND),
    "file_truncated": ("file_at_mention", POLICY_BYTE_IDENTICAL_RESEND),
    "pasted_text": ("file_at_mention", POLICY_BYTE_IDENTICAL_RESEND),
    "pasted_content": ("file_at_mention", POLICY_BYTE_IDENTICAL_RESEND),
    "clipboard": ("file_at_mention", POLICY_BYTE_IDENTICAL_RESEND),
    "notebook": ("file_at_mention", POLICY_BYTE_IDENTICAL_RESEND),
    "colab_notebook": ("file_at_mention", POLICY_BYTE_IDENTICAL_RESEND),
    "text_attachment": ("file_at_mention", POLICY_BYTE_IDENTICAL_RESEND),
    "code_attachment": ("file_at_mention", POLICY_BYTE_IDENTICAL_RESEND),
    "diff_attachment": ("file_at_mention", POLICY_BYTE_IDENTICAL_RESEND),

    # --- Post-compaction restored files & summaries ---
    "compact_file_reference": ("file_post_compact", POLICY_BYTE_IDENTICAL_RESEND),
    "post_compact_file": ("file_post_compact", POLICY_BYTE_IDENTICAL_RESEND),
    "restored_file": ("file_post_compact", POLICY_BYTE_IDENTICAL_RESEND),
    "restored_files": ("file_post_compact", POLICY_BYTE_IDENTICAL_RESEND),
    "restored_context": ("file_post_compact", POLICY_BYTE_IDENTICAL_RESEND),
    "compact_summary": ("file_post_compact", POLICY_BYTE_IDENTICAL_RESEND),
    "compact_context": ("file_post_compact", POLICY_BYTE_IDENTICAL_RESEND),
    "post_compact_summary": ("file_post_compact", POLICY_BYTE_IDENTICAL_RESEND),
    "post_compact_context": ("file_post_compact", POLICY_BYTE_IDENTICAL_RESEND),
    "post_compact_restore": ("file_post_compact", POLICY_BYTE_IDENTICAL_RESEND),
    "compaction_context": ("file_post_compact", POLICY_BYTE_IDENTICAL_RESEND),

    # --- Todo / task lists & async task notifications ---
    "todo": ("todo_and_task", POLICY_BYTE_IDENTICAL_RESEND),
    "todo_list": ("todo_and_task", POLICY_BYTE_IDENTICAL_RESEND),
    "todo_update": ("todo_and_task", POLICY_BYTE_IDENTICAL_RESEND),
    "todo_reminder": ("todo_and_task", POLICY_STALE_REMINDER),
    "todo_reminder_delta": ("todo_and_task", POLICY_STALE_REMINDER),
    "todo_nudge": ("todo_and_task", POLICY_STALE_REMINDER),
    "task_reminder": ("todo_and_task", POLICY_STALE_REMINDER),
    "task_status": ("todo_and_task", POLICY_BYTE_IDENTICAL_RESEND),
    "task_progress": ("todo_and_task", POLICY_BYTE_IDENTICAL_RESEND),
    "task_list": ("todo_and_task", POLICY_BYTE_IDENTICAL_RESEND),
    "task_list_delta": ("todo_and_task", POLICY_BYTE_IDENTICAL_RESEND),
    "task_update": ("todo_and_task", POLICY_BYTE_IDENTICAL_RESEND),
    "task_output": ("todo_and_task", POLICY_NEVER_AUTO_REDUCE),
    "task_result": ("todo_and_task", POLICY_NEVER_AUTO_REDUCE),
    "tasks": ("todo_and_task", POLICY_BYTE_IDENTICAL_RESEND),
    "queued_command": ("todo_and_task", POLICY_NEVER_AUTO_REDUCE),
    "background_task": ("todo_and_task", POLICY_NEVER_AUTO_REDUCE),
    "background_task_status": ("todo_and_task", POLICY_NEVER_AUTO_REDUCE),
    "background_shell": ("todo_and_task", POLICY_NEVER_AUTO_REDUCE),
    "background_shell_status": ("todo_and_task", POLICY_NEVER_AUTO_REDUCE),
    "background_shell_output": ("todo_and_task", POLICY_NEVER_AUTO_REDUCE),
    "background_remote_session_status": ("todo_and_task", POLICY_NEVER_AUTO_REDUCE),
    "background_agent_status": ("todo_and_task", POLICY_NEVER_AUTO_REDUCE),
    "async_agent_status": ("todo_and_task", POLICY_NEVER_AUTO_REDUCE),
    "async_task_status": ("todo_and_task", POLICY_NEVER_AUTO_REDUCE),
    "async_task_notification": ("todo_and_task", POLICY_NEVER_AUTO_REDUCE),
    "task_notification": ("todo_and_task", POLICY_NEVER_AUTO_REDUCE),
    "subagent_status": ("todo_and_task", POLICY_NEVER_AUTO_REDUCE),
    "subagent_result": ("todo_and_task", POLICY_NEVER_AUTO_REDUCE),
    "subagent_notification": ("todo_and_task", POLICY_NEVER_AUTO_REDUCE),
    "agent_status": ("todo_and_task", POLICY_NEVER_AUTO_REDUCE),
    "agent_mention": ("todo_and_task", POLICY_NEVER_AUTO_REDUCE),
    "agent_notification": ("todo_and_task", POLICY_NEVER_AUTO_REDUCE),
    "teammate_mailbox": ("todo_and_task", POLICY_NEVER_AUTO_REDUCE),
    "teammate_notification": ("todo_and_task", POLICY_NEVER_AUTO_REDUCE),
    "team_context": ("todo_and_task", POLICY_NEVER_AUTO_REDUCE),
    "team_message": ("todo_and_task", POLICY_NEVER_AUTO_REDUCE),
    "team_update": ("todo_and_task", POLICY_NEVER_AUTO_REDUCE),
    "mailbox_message": ("todo_and_task", POLICY_NEVER_AUTO_REDUCE),
    "ultraplan_session": ("todo_and_task", POLICY_NEVER_AUTO_REDUCE),
    "cron_task": ("todo_and_task", POLICY_NEVER_AUTO_REDUCE),
    "scheduled_task": ("todo_and_task", POLICY_NEVER_AUTO_REDUCE),
    "wakeup_notification": ("todo_and_task", POLICY_NEVER_AUTO_REDUCE),
    "shell_status": ("todo_and_task", POLICY_NEVER_AUTO_REDUCE),
    "shell_output": ("todo_and_task", POLICY_NEVER_AUTO_REDUCE),

    # --- Deferred tools / MCP instructions / agent listings ---
    "deferred_tools_delta": ("deferred_tools_listing", POLICY_BYTE_IDENTICAL_RESEND),
    "deferred_tools": ("deferred_tools_listing", POLICY_BYTE_IDENTICAL_RESEND),
    "deferred_tools_list": ("deferred_tools_listing", POLICY_BYTE_IDENTICAL_RESEND),
    "deferred_tools_snapshot": ("deferred_tools_listing", POLICY_BYTE_IDENTICAL_RESEND),
    "deferred_tools_reminder": ("deferred_tools_listing", POLICY_STALE_REMINDER),
    "available_tools": ("deferred_tools_listing", POLICY_BYTE_IDENTICAL_RESEND),
    "available_deferred_tools": ("deferred_tools_listing", POLICY_BYTE_IDENTICAL_RESEND),
    "tool_listing": ("deferred_tools_listing", POLICY_BYTE_IDENTICAL_RESEND),
    "tool_list_delta": ("deferred_tools_listing", POLICY_BYTE_IDENTICAL_RESEND),
    "tool_delta": ("deferred_tools_listing", POLICY_BYTE_IDENTICAL_RESEND),
    "tool_definitions": ("deferred_tools_listing", POLICY_BYTE_IDENTICAL_RESEND),
    "tool_definitions_delta": ("deferred_tools_listing", POLICY_BYTE_IDENTICAL_RESEND),
    "tool_search": ("deferred_tools_listing", POLICY_BYTE_IDENTICAL_RESEND),
    "tool_search_result": ("deferred_tools_listing", POLICY_BYTE_IDENTICAL_RESEND),
    "tool_search_results": ("deferred_tools_listing", POLICY_BYTE_IDENTICAL_RESEND),
    "surfaced_tools": ("deferred_tools_listing", POLICY_BYTE_IDENTICAL_RESEND),
    "loaded_tools": ("deferred_tools_listing", POLICY_BYTE_IDENTICAL_RESEND),
    "agent_listing": ("deferred_tools_listing", POLICY_BYTE_IDENTICAL_RESEND),
    "agent_listing_delta": ("deferred_tools_listing", POLICY_BYTE_IDENTICAL_RESEND),
    "agent_listing_snapshot": ("deferred_tools_listing", POLICY_BYTE_IDENTICAL_RESEND),
    "mcp_instructions_delta": ("deferred_tools_listing", POLICY_BYTE_IDENTICAL_RESEND),
    "mcp_server_instructions": ("deferred_tools_listing", POLICY_BYTE_IDENTICAL_RESEND),
    "mcp_tools": ("deferred_tools_listing", POLICY_BYTE_IDENTICAL_RESEND),
    "mcp_tools_delta": ("deferred_tools_listing", POLICY_BYTE_IDENTICAL_RESEND),
    "mcp_tool_list": ("deferred_tools_listing", POLICY_BYTE_IDENTICAL_RESEND),
    "mcp_delta": ("deferred_tools_listing", POLICY_BYTE_IDENTICAL_RESEND),
    "mcp_server_status": ("deferred_tools_listing", POLICY_BYTE_IDENTICAL_RESEND),

    # --- Skills & commands ---
    "skill_listing": ("skill_listing_and_invoked", POLICY_BYTE_IDENTICAL_RESEND),
    "skill_listing_delta": ("skill_listing_and_invoked", POLICY_BYTE_IDENTICAL_RESEND),
    "skills_delta": ("skill_listing_and_invoked", POLICY_BYTE_IDENTICAL_RESEND),
    "skill_reminder": ("skill_listing_and_invoked", POLICY_STALE_REMINDER),
    "invoked_skills": ("skill_listing_and_invoked", POLICY_NEVER_AUTO_REDUCE),
    "dynamic_skill": ("skill_listing_and_invoked", POLICY_NEVER_AUTO_REDUCE),
    "skill_discovery": ("skill_listing_and_invoked", POLICY_BYTE_IDENTICAL_RESEND),
    "skill_content": ("skill_listing_and_invoked", POLICY_BYTE_IDENTICAL_RESEND),
    "skill_context": ("skill_listing_and_invoked", POLICY_BYTE_IDENTICAL_RESEND),
    "skill_instructions": ("skill_listing_and_invoked", POLICY_BYTE_IDENTICAL_RESEND),
    "command_permissions": ("skill_listing_and_invoked", POLICY_NEVER_AUTO_REDUCE),
    "slash_command": ("skill_listing_and_invoked", POLICY_NEVER_AUTO_REDUCE),
    "slash_commands": ("skill_listing_and_invoked", POLICY_BYTE_IDENTICAL_RESEND),
    "command_listing": ("skill_listing_and_invoked", POLICY_BYTE_IDENTICAL_RESEND),
    "command_listing_delta": ("skill_listing_and_invoked", POLICY_BYTE_IDENTICAL_RESEND),
    "commands_delta": ("skill_listing_and_invoked", POLICY_BYTE_IDENTICAL_RESEND),
    "command_context": ("skill_listing_and_invoked", POLICY_BYTE_IDENTICAL_RESEND),
    "plugin_context": ("skill_listing_and_invoked", POLICY_BYTE_IDENTICAL_RESEND),
    "plugin_instructions": ("skill_listing_and_invoked", POLICY_BYTE_IDENTICAL_RESEND),

    # --- MCP resources & prompts ---
    "mcp_resource": ("mcp_resource", POLICY_EXACT_HASH_REPEAT),
    "mcp_resource_update": ("mcp_resource", POLICY_EXACT_HASH_REPEAT),
    "mcp_resources_delta": ("mcp_resource", POLICY_EXACT_HASH_REPEAT),
    "mcp_prompt": ("mcp_resource", POLICY_BYTE_IDENTICAL_RESEND),
    "mcp_prompts_delta": ("mcp_resource", POLICY_BYTE_IDENTICAL_RESEND),
    "resource": ("mcp_resource", POLICY_EXACT_HASH_REPEAT),

    # --- Hook additionalContext / responses ---
    "hook_additional_context": ("hook_additional_context_other", POLICY_EXACT_HASH_REPEAT),
    "hook_additional_context_delta": ("hook_additional_context_other", POLICY_EXACT_HASH_REPEAT),
    "hook_context": ("hook_additional_context_other", POLICY_EXACT_HASH_REPEAT),
    "hook_output": ("hook_additional_context_other", POLICY_EXACT_HASH_REPEAT),
    "hook_message": ("hook_additional_context_other", POLICY_BYTE_IDENTICAL_RESEND),
    "hook_reminder": ("hook_additional_context_other", POLICY_STALE_REMINDER),
    "async_hook_response": ("hook_additional_context_other", POLICY_EXACT_HASH_REPEAT),
    "hook_blocking_error": ("hook_additional_context_other", POLICY_NEVER_AUTO_REDUCE),
    "hook_non_blocking_error": ("hook_additional_context_other", POLICY_NEVER_AUTO_REDUCE),
    "hook_error": ("hook_additional_context_other", POLICY_NEVER_AUTO_REDUCE),
    "hook_warning": ("hook_additional_context_other", POLICY_NEVER_AUTO_REDUCE),

    # --- Diagnostics ---
    "diagnostics": ("diagnostics", POLICY_EXACT_HASH_REPEAT),
    "new_diagnostics": ("diagnostics", POLICY_EXACT_HASH_REPEAT),
    "diagnostic_delta": ("diagnostics", POLICY_EXACT_HASH_REPEAT),
    "ide_diagnostics": ("diagnostics", POLICY_EXACT_HASH_REPEAT),
    "lint_diagnostics": ("diagnostics", POLICY_EXACT_HASH_REPEAT),
    "lsp_diagnostics": ("diagnostics", POLICY_EXACT_HASH_REPEAT),
    "lsp_context": ("diagnostics", POLICY_EXACT_HASH_REPEAT),

    # --- Plan mode & permissions ---
    "plan_mode": ("plan_mode", POLICY_BYTE_IDENTICAL_RESEND),
    "plan_mode_reentry": ("plan_mode", POLICY_STALE_REMINDER),
    "plan_mode_reminder": ("plan_mode", POLICY_STALE_REMINDER),
    "plan_reminder": ("plan_mode", POLICY_STALE_REMINDER),
    "plan_nudge": ("plan_mode", POLICY_STALE_REMINDER),
    "plan_mode_exit": ("plan_mode", POLICY_NEVER_AUTO_REDUCE),
    "verify_plan_reminder": ("plan_mode", POLICY_STALE_REMINDER),
    "verify_plan": ("plan_mode", POLICY_STALE_REMINDER),
    "verify_reminder": ("plan_mode", POLICY_STALE_REMINDER),
    "plan_file_reference": ("plan_mode", POLICY_BYTE_IDENTICAL_RESEND),
    "plan_file": ("plan_mode", POLICY_BYTE_IDENTICAL_RESEND),
    "plan_context": ("plan_mode", POLICY_BYTE_IDENTICAL_RESEND),
    "plan_update": ("plan_mode", POLICY_BYTE_IDENTICAL_RESEND),
    "ultraplan": ("plan_mode", POLICY_BYTE_IDENTICAL_RESEND),
    "ultraplan_context": ("plan_mode", POLICY_BYTE_IDENTICAL_RESEND),
    "delegate_mode": ("plan_mode", POLICY_NEVER_AUTO_REDUCE),
    "delegate_mode_exit": ("plan_mode", POLICY_NEVER_AUTO_REDUCE),

    # --- Memory, instructions, rules, environment & reminders ---
    "instructions": ("memory_and_instructions", POLICY_BYTE_IDENTICAL_RESEND),
    "instructions_delta": ("memory_and_instructions", POLICY_BYTE_IDENTICAL_RESEND),
    "nested_instructions": ("memory_and_instructions", POLICY_EXACT_HASH_REPEAT),
    "nested_memory": ("memory_and_instructions", POLICY_EXACT_HASH_REPEAT),
    "claude_md": ("memory_and_instructions", POLICY_EXACT_HASH_REPEAT),
    "claude_md_delta": ("memory_and_instructions", POLICY_EXACT_HASH_REPEAT),
    "claude_md_instructions": ("memory_and_instructions", POLICY_EXACT_HASH_REPEAT),
    "agents_md": ("memory_and_instructions", POLICY_EXACT_HASH_REPEAT),
    "memory": ("memory_and_instructions", POLICY_BYTE_IDENTICAL_RESEND),
    "memory_file": ("memory_and_instructions", POLICY_EXACT_HASH_REPEAT),
    "memory_files": ("memory_and_instructions", POLICY_EXACT_HASH_REPEAT),
    "memory_delta": ("memory_and_instructions", POLICY_EXACT_HASH_REPEAT),
    "memory_context": ("memory_and_instructions", POLICY_BYTE_IDENTICAL_RESEND),
    "memory_entry": ("memory_and_instructions", POLICY_BYTE_IDENTICAL_RESEND),
    "memory_recall": ("memory_and_instructions", POLICY_BYTE_IDENTICAL_RESEND),
    "memory_reminder": ("memory_and_instructions", POLICY_STALE_REMINDER),
    "auto_memory_reminder": ("memory_and_instructions", POLICY_STALE_REMINDER),
    "ultramemory": ("memory_and_instructions", POLICY_BYTE_IDENTICAL_RESEND),
    "ultramemory_delta": ("memory_and_instructions", POLICY_BYTE_IDENTICAL_RESEND),
    "relevant_memories": ("memory_and_instructions", POLICY_BYTE_IDENTICAL_RESEND),
    "session_memory": ("memory_and_instructions", POLICY_BYTE_IDENTICAL_RESEND),
    "session_memory_delta": ("memory_and_instructions", POLICY_BYTE_IDENTICAL_RESEND),
    "auto_memory": ("memory_and_instructions", POLICY_BYTE_IDENTICAL_RESEND),
    "auto_memory_delta": ("memory_and_instructions", POLICY_BYTE_IDENTICAL_RESEND),
    "user_memory": ("memory_and_instructions", POLICY_EXACT_HASH_REPEAT),
    "project_memory": ("memory_and_instructions", POLICY_EXACT_HASH_REPEAT),
    "local_memory": ("memory_and_instructions", POLICY_EXACT_HASH_REPEAT),
    "memory_reload": ("memory_and_instructions", POLICY_EXACT_HASH_REPEAT),
    "rules": ("memory_and_instructions", POLICY_EXACT_HASH_REPEAT),
    "rules_delta": ("memory_and_instructions", POLICY_EXACT_HASH_REPEAT),
    "rules_loaded": ("memory_and_instructions", POLICY_EXACT_HASH_REPEAT),
    "rule_file": ("memory_and_instructions", POLICY_EXACT_HASH_REPEAT),
    "path_rules": ("memory_and_instructions", POLICY_EXACT_HASH_REPEAT),
    "scoped_rules": ("memory_and_instructions", POLICY_EXACT_HASH_REPEAT),
    "output_style": ("memory_and_instructions", POLICY_EXACT_HASH_REPEAT),
    "output_style_reminder": ("memory_and_instructions", POLICY_STALE_REMINDER),
    "critical_system_reminder": ("memory_and_instructions", POLICY_NEVER_AUTO_REDUCE),
    "system_reminder": ("memory_and_instructions", POLICY_STALE_REMINDER),
    "context_reminder": ("memory_and_instructions", POLICY_STALE_REMINDER),
    "turn_reminder": ("memory_and_instructions", POLICY_STALE_REMINDER),
    "mode_reminder": ("memory_and_instructions", POLICY_STALE_REMINDER),
    "stale_reminder": ("memory_and_instructions", POLICY_STALE_REMINDER),
    "compaction_reminder": ("memory_and_instructions", POLICY_STALE_REMINDER),
    "fast_mode_reminder": ("memory_and_instructions", POLICY_STALE_REMINDER),
    "reminder": ("memory_and_instructions", POLICY_STALE_REMINDER),
    "nudge": ("memory_and_instructions", POLICY_STALE_REMINDER),
    "date_change": ("memory_and_instructions", POLICY_NEVER_AUTO_REDUCE),
    "directory_instructions": ("memory_and_instructions", POLICY_EXACT_HASH_REPEAT),
    "git_status": ("memory_and_instructions", POLICY_EXACT_HASH_REPEAT),
    "git_diff": ("memory_and_instructions", POLICY_EXACT_HASH_REPEAT),
    "git_context": ("memory_and_instructions", POLICY_EXACT_HASH_REPEAT),
    "git_branch": ("memory_and_instructions", POLICY_EXACT_HASH_REPEAT),
    "git_log": ("memory_and_instructions", POLICY_EXACT_HASH_REPEAT),
    "env_context": ("memory_and_instructions", POLICY_EXACT_HASH_REPEAT),
    "environment_context": ("memory_and_instructions", POLICY_EXACT_HASH_REPEAT),
    "workspace_context": ("memory_and_instructions", POLICY_EXACT_HASH_REPEAT),
    "project_context": ("memory_and_instructions", POLICY_EXACT_HASH_REPEAT),
    "cwd_context": ("memory_and_instructions", POLICY_EXACT_HASH_REPEAT),
    "worktree_context": ("memory_and_instructions", POLICY_EXACT_HASH_REPEAT),
    "worktree_status": ("memory_and_instructions", POLICY_EXACT_HASH_REPEAT),
    "session_context": ("memory_and_instructions", POLICY_BYTE_IDENTICAL_RESEND),
    "session_start_context": ("memory_and_instructions", POLICY_BYTE_IDENTICAL_RESEND),
    "session_resume_context": ("memory_and_instructions", POLICY_BYTE_IDENTICAL_RESEND),
    "resume_context": ("memory_and_instructions", POLICY_BYTE_IDENTICAL_RESEND),
    "system_context": ("memory_and_instructions", POLICY_BYTE_IDENTICAL_RESEND),
    "system_info": ("memory_and_instructions", POLICY_EXACT_HASH_REPEAT),
    "fast_mode_info": ("memory_and_instructions", POLICY_EXACT_HASH_REPEAT),
    "fast_mode": ("memory_and_instructions", POLICY_EXACT_HASH_REPEAT),
    "effort_mode": ("memory_and_instructions", POLICY_EXACT_HASH_REPEAT),
    "effort_level": ("memory_and_instructions", POLICY_EXACT_HASH_REPEAT),
    "permission_mode": ("memory_and_instructions", POLICY_NEVER_AUTO_REDUCE),
    "permission_reminder": ("memory_and_instructions", POLICY_NEVER_AUTO_REDUCE),
    "permission_context": ("memory_and_instructions", POLICY_NEVER_AUTO_REDUCE),
    "sandbox_mode": ("memory_and_instructions", POLICY_NEVER_AUTO_REDUCE),
    "sandbox_status": ("memory_and_instructions", POLICY_NEVER_AUTO_REDUCE),
    "security_reminder": ("memory_and_instructions", POLICY_NEVER_AUTO_REDUCE),
    "max_turns_reached": ("memory_and_instructions", POLICY_NEVER_AUTO_REDUCE),
    "autocompact_disabled": ("memory_and_instructions", POLICY_NEVER_AUTO_REDUCE),
    "token_budget_warning": ("memory_and_instructions", POLICY_NEVER_AUTO_REDUCE),
    "context_limit_warning": ("memory_and_instructions", POLICY_NEVER_AUTO_REDUCE),
    "context_warning": ("memory_and_instructions", POLICY_NEVER_AUTO_REDUCE),
    "budget_warning": ("memory_and_instructions", POLICY_NEVER_AUTO_REDUCE),
    "error_reminder": ("memory_and_instructions", POLICY_NEVER_AUTO_REDUCE),

    # --- Images / media ---
    "image": ("image_and_media", POLICY_BYTE_IDENTICAL_RESEND),
    "edited_image_file": ("image_and_media", POLICY_BYTE_IDENTICAL_RESEND),
    "pdf": ("image_and_media", POLICY_BYTE_IDENTICAL_RESEND),
    "document": ("image_and_media", POLICY_BYTE_IDENTICAL_RESEND),
    "screenshot": ("image_and_media", POLICY_BYTE_IDENTICAL_RESEND),

    # --- Non-context / UI-only telemetry attachments ---
    "hook_system_message": ("non_context_telemetry", POLICY_NEVER_AUTO_REDUCE),
    "hook_progress": ("non_context_telemetry", POLICY_NEVER_AUTO_REDUCE),
    "hook_cancelled": ("non_context_telemetry", POLICY_NEVER_AUTO_REDUCE),
    "hook_permission_decision": ("non_context_telemetry", POLICY_NEVER_AUTO_REDUCE),
    "hook_stopped_continuation": ("non_context_telemetry", POLICY_NEVER_AUTO_REDUCE),
    "hook_success": ("non_context_telemetry", POLICY_NEVER_AUTO_REDUCE),
    "token_usage": ("non_context_telemetry", POLICY_NEVER_AUTO_REDUCE),
    "token_budget": ("non_context_telemetry", POLICY_NEVER_AUTO_REDUCE),
    "context_usage": ("non_context_telemetry", POLICY_NEVER_AUTO_REDUCE),
    "cost_usage": ("non_context_telemetry", POLICY_NEVER_AUTO_REDUCE),
    "session_cost": ("non_context_telemetry", POLICY_NEVER_AUTO_REDUCE),
    "usage_update": ("non_context_telemetry", POLICY_NEVER_AUTO_REDUCE),
    "budget_usd": ("non_context_telemetry", POLICY_NEVER_AUTO_REDUCE),
    "rate_limit": ("non_context_telemetry", POLICY_NEVER_AUTO_REDUCE),
    "status_line": ("non_context_telemetry", POLICY_NEVER_AUTO_REDUCE),
    "structured_output": ("non_context_telemetry", POLICY_NEVER_AUTO_REDUCE),
    "companion_intro": ("non_context_telemetry", POLICY_NEVER_AUTO_REDUCE),
    "heartbeat": ("non_context_telemetry", POLICY_NEVER_AUTO_REDUCE),
    "telemetry": ("non_context_telemetry", POLICY_NEVER_AUTO_REDUCE),
    "metrics": ("non_context_telemetry", POLICY_NEVER_AUTO_REDUCE),
    "ui_notice": ("non_context_telemetry", POLICY_NEVER_AUTO_REDUCE),
    "ui_banner": ("non_context_telemetry", POLICY_NEVER_AUTO_REDUCE),
    "notification": ("non_context_telemetry", POLICY_NEVER_AUTO_REDUCE),
    "prompt_suggestion": ("non_context_telemetry", POLICY_NEVER_AUTO_REDUCE),
    "thinking_budget": ("non_context_telemetry", POLICY_NEVER_AUTO_REDUCE),
    "output_token_limit": ("non_context_telemetry", POLICY_NEVER_AUTO_REDUCE),
    "model_info": ("non_context_telemetry", POLICY_NEVER_AUTO_REDUCE),
    "account_info": ("non_context_telemetry", POLICY_NEVER_AUTO_REDUCE),
}

RAW_TYPE_TO_CLASS: dict[str, str] = {k: v[0] for k, v in REVIEWED_ATTACHMENT_CATALOG.items()}
KNOWN_ATTACHMENT_TYPES: tuple[str, ...] = tuple(sorted(REVIEWED_ATTACHMENT_CATALOG.keys())) + ("unrecognized_type",)


def is_safe_schema_type_name(raw_type: str) -> bool:
    """Return True iff `raw_type` is a safe lowercase schema identifier (never content/path/secret)."""
    if not isinstance(raw_type, str):
        return False
    low = raw_type.strip()
    if not low or len(low) > 48:
        return False
    if not _SAFE_SCHEMA_TYPE_RE.fullmatch(low):
        return False
    if _LONG_DIGIT_RUN_RE.search(low) or _HEX_TOKEN_RE.search(low):
        return False
    return True


def load_reviewed_allowlist(
    path: Optional[Path],
    valid_classes: frozenset[str],
) -> dict[str, tuple[str, str]]:
    """Load an optional external reviewed category allowlist JSON overlay.

    Schema: {"type_name": {"category": "<closed_class>", "policy": "<reducible_policy>"}}
    Unknown/invalid entries or symlinks raise ValueError (fail closed).
    """
    catalog = dict(REVIEWED_ATTACHMENT_CATALOG)
    if path is None:
        return catalog
    p = Path(path)
    if p.is_symlink() or not p.is_file():
        raise ValueError("invalid_allowlist_path")
    data = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(data, Mapping):
        raise ValueError("allowlist_must_be_object")
    for raw_k, entry in data.items():
        if not isinstance(raw_k, str) or not is_safe_schema_type_name(raw_k.strip()):
            raise ValueError(f"invalid_allowlist_type_name:{raw_k!r}")
        if not isinstance(entry, Mapping):
            raise ValueError(f"invalid_allowlist_entry:{raw_k!r}")
        cat = str(entry.get("category") or "").strip()
        pol = str(entry.get("policy") or POLICY_NEVER_AUTO_REDUCE).strip()
        if cat not in valid_classes or pol not in VALID_REDUCIBLE_POLICIES:
            raise ValueError(f"invalid_allowlist_mapping:{raw_k!r}")
        catalog[raw_k.strip()] = (cat, pol)
    return catalog
