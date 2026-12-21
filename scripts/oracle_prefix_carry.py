#!/usr/bin/env python3
"""Measure always-loaded prefix carry cost by component class and unused loaded tools
(aggregates only, strict allowlist privacy self-check).

Reuses scripts/bench_replay.py, scripts/oracle_workload_parse.py,
scripts/oracle_workload_session.py, scripts/oracle_workload_billing.py, and
scripts/oracle_workload_format.py. Emits aggregates only (never transcript text,
file paths, MCP server names, skill names, agent names, or command arguments)
and enforces oracle_workload_format.privacy_self_check before printing.

Compatible with Python 3.9 and isolated stdlib-only invocation:
  python3 -I -S -B scripts/oracle_prefix_carry.py <export_dir> [--json]
"""

from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
import statistics
import sys
from typing import Any, Optional

_SCRIPTS_DIR = Path(__file__).resolve().parent

try:
    from scripts import bench_replay as _replay
    from scripts import oracle_system_prompt as _sys_decomp
    from scripts import oracle_workload_billing as _billing
    from scripts import oracle_workload_format as _fmt
    from scripts import oracle_workload_session as _sess
except ImportError:
    if str(_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(_SCRIPTS_DIR))
    import bench_replay as _replay
    import oracle_system_prompt as _sys_decomp
    import oracle_workload_billing as _billing
    import oracle_workload_format as _fmt
    import oracle_workload_session as _sess

SCHEMA_VERSION = 1

PREFIX_CLASSES: tuple[str, ...] = (
    "system_prompt", "developer_instructions", "session_start_hooks",
    "builtin_tool_schemas", "builtin_deferred_menu",
    "mcp_eager_schemas", "mcp_deferred_menu", "mcp_instructions",
    "skill_listing", "agent_listing",
)

# Conservative deferred menu-line token estimate per MCP tool (matches Claude Code).
DEFERRED_MENU_TOKENS_PER_TOOL = 16

_MCP_TOOL_RE = re.compile(r"^mcp__([A-Za-z0-9_.:-]+?)__([A-Za-z0-9_.:-]+)$")
_SKILL_LINE_RE = re.compile(r"^(?:\s*(?:[-*]\s+)?/?)([\w.-]+(?::[\w.-]+)*)(?=:\s)")
_AGENT_LINE_RE = re.compile(r"^(?:\s*(?:[-*]\s+)?)([\w.-]+(?::[\w.-]+)*)(?=[\s:(])")
_SLASH_CMD_RE = re.compile(r"(?:^|\s)/([\w.-]+(?::[\w.-]+)*)\b")
_CMD_NAME_TAG_RE = re.compile(r"<command-name>\s*/?([\w.-]+(?::[\w.-]+)*)\s*</command-name>")
_CODEX_INJECTED_PREFIXES = (
    "# AGENTS.md instructions", "<environment_context>", "<user_instructions>", "<INSTRUCTIONS>",
)

# Public built-in harness tool names (never user PII). Non-MCP tools outside
# this closed set are counted anonymously under custom_non_mcp_never_called_count.
KNOWN_BUILTIN_TOOLS: frozenset[str] = frozenset({
    "Agent", "AskUserQuestion", "Bash", "CronCreate", "CronDelete", "CronList", "Edit",
    "EnterPlanMode", "EnterWorktree", "ExitPlanMode", "ExitWorktree", "Glob", "Grep", "LSP",
    "ListAgents", "ListMcpResourcesTool", "Monitor", "MultiEdit", "NotebookEdit", "PowerShell",
    "Read", "ReadMcpResourceTool", "RemoteTrigger", "ScheduleWakeup", "SendMessage", "Skill",
    "Task", "TaskCreate", "TaskGet", "TaskList", "TaskOutput", "TaskStop", "TaskUpdate",
    "TodoWrite", "ToolSearch", "WebFetch", "WebSearch", "Write", "apply_patch", "close_agent",
    "exec_command", "list_mcp_resource_templates", "list_mcp_resources", "read_mcp_resource",
    "request_user_input", "send_input", "shell", "shell_command", "spawn_agent", "update_plan",
    "view_image", "wait", "wait_agent", "write_stdin",
})

ALLOWED_REPORT_STRINGS: frozenset[str] = frozenset({
    "schema_version", "aggregates_only", "estimator", "deferred_menu_tokens_per_tool",
    "estimate_tokens_3.3_ascii_1.0_cjk", "corpus", "sessions", "sessions_by_runtime",
    "requests_total", "requests_with_usage", "requests_with_cache_read", "reference_bill_units",
    "model_card_units_total", "model_card_cost_usd_total", "claude", "codex", "unknown",
    "prefix_summary", "total_prefix_carried_tokens", "mean_prefix_tokens_per_request",
    "total_prefix_carry_units", "mean_prefix_units_per_session", "prefix_pct_of_reference_bill",
    "total_prefix_model_card_units", "total_prefix_cost_usd", "unused_summary",
    "unused_carried_tokens", "unused_carry_units", "unused_units_per_session",
    "unused_pct_of_prefix_units", "unused_pct_of_reference_bill", "unused_model_card_units",
    "unused_cost_usd", "actionable_unused_carry_units", "actionable_unused_units_per_session",
    "actionable_unused_pct_of_bill", "eager_mcp_deferral_savable_units",
    "eager_mcp_deferral_units_per_session", "eager_mcp_deferral_pct_of_bill",
    "theoretical_oracle_ceiling_units", "theoretical_oracle_ceiling_pct_of_bill",
    "actionable_zero_loss_ceiling_units", "actionable_zero_loss_ceiling_pct_of_bill",
    "by_component_class", "tokens_median_per_session", "tokens_max_per_session",
    "carried_tokens", "carry_units", "units_per_session", "pct_of_prefix_units",
    "pct_of_reference_bill", "unused_tokens_median_per_session", "unused_pct_of_class_units",
    "never_called_summary", "builtin_tools_loaded_sessions", "builtin_tools_never_called_ranking",
    "tool", "sessions_loaded", "sessions_called", "sessions_never_called",
    "never_called_rate_pct", "custom_non_mcp_never_called_instances", "mcp_servers_loaded_total",
    "mcp_servers_called_total", "mcp_servers_never_called_total", "mcp_tools_loaded_total",
    "mcp_tools_called_total", "mcp_tools_never_called_total", "mcp_eager_tools_never_called_total",
    "mcp_deferred_tools_never_called_total", "skills_loaded_total", "skills_called_total",
    "skills_never_called_total", "agents_loaded_total", "agents_called_total",
    "agents_never_called_total", "top_unused_mcp_servers_anon", "rank", "loading_mode", "eager",
    "deferred", "mixed", "tools_loaded", "tools_called", "prefix_tokens_median",
    "instruction_tokens_median", "deferral_savable_units", "per_session", "session_ordinal",
    "runtime", "prefix_tokens_final", "prefix_carried_tokens", "prefix_carry_units",
    "unused_prefix_carry_units", "actionable_unused_units", "eager_mcp_deferral_units",
    "component_tokens", "component_carry_units", "component_unused_units",
    "never_called_builtin_tools", "custom_non_mcp_never_called_count", "mcp_servers_loaded",
    "mcp_servers_called", "mcp_servers_never_called", "mcp_tools_loaded", "mcp_tools_called",
    "mcp_tools_never_called", "skills_loaded", "skills_called", "skills_never_called",
    "agents_loaded", "agents_called", "agents_never_called", "privacy_self_check", "passed",
}) | set(PREFIX_CLASSES) | set(KNOWN_BUILTIN_TOOLS) | set(_sys_decomp.ALLOWED_SYSTEM_PROMPT_STRINGS)


def _pct(part: float, whole: float) -> float:
    return round((part * 100.0 / whole), 2) if whole > 0 else 0.0


def _content_hash(text: str) -> str:
    return hashlib.sha256(text.strip().encode("utf-8", errors="replace")).hexdigest()


def _mcp_server(name: str) -> Optional[str]:
    m = _MCP_TOOL_RE.fullmatch(name) if isinstance(name, str) else None
    return m.group(1) if m else None


def _normalize_server(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "_", name).lower()


def _tool_text(obj: Any) -> str:
    return obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def _is_tool_def(obj: Any) -> bool:
    return (
        isinstance(obj, dict)
        and isinstance(obj.get("name"), str)
        and bool(obj["name"].strip())
        and isinstance(obj.get("input_schema", obj.get("inputSchema", obj.get("parameters"))), dict)
    )


def _parse_skill_listing(content: str) -> tuple[int, dict[str, int]]:
    """Split a skill_listing attachment into (framing_tokens, {skill_name: tokens})."""
    total_tok = _replay.estimate_billed(content)
    skills: dict[str, int] = {}
    cur_name: Optional[str] = None
    cur_lines: list[str] = []

    def _flush() -> None:
        nonlocal cur_name
        if cur_name is not None and cur_lines:
            skills[cur_name] = skills.get(cur_name, 0) + _replay.estimate_billed("\n".join(cur_lines))
        cur_name = None
        cur_lines.clear()

    for line in content.splitlines():
        m = _SKILL_LINE_RE.match(line)
        if m:
            _flush()
            cur_name = m.group(1).strip()
            cur_lines.append(line)
        elif cur_name is not None and line.startswith((" ", "\t")) and line.strip():
            cur_lines.append(line)
        elif cur_name is not None and not line.strip():
            _flush()
    _flush()

    if not skills:
        return total_tok, {}
    sum_skills = sum(skills.values())
    if sum_skills > total_tok and sum_skills > 0:
        scale = total_tok / sum_skills
        skills = {k: max(1, int(round(v * scale))) for k, v in skills.items()}
        sum_skills = sum(skills.values())
    return max(0, total_tok - sum_skills), skills


@dataclass
class PrefixRequestState:
    req_index: int
    class_tokens: dict[str, int]
    builtin_eager: dict[str, int]
    builtin_deferred: dict[str, int]
    mcp_eager: dict[str, tuple[str, int]]
    mcp_deferred: dict[str, tuple[str, int]]
    mcp_instructions: dict[str, int]
    skills: dict[str, int]
    skill_framing: int
    agents: dict[str, int]
    sys_parts: dict[str, int]
    sys_dup: int
    sys_bp: int
    sys_comb: int


class PrefixObserver:
    """Single-pass observer decomposing always-loaded prefix tokens and tool/skill usage."""

    def __init__(self) -> None:
        self.seen_hashes: set[str] = set()
        self.fixed_class_tokens: dict[str, int] = {
            "system_prompt": 0, "developer_instructions": 0, "session_start_hooks": 0,
        }
        self.sys_tracker = _sys_decomp.SystemPromptTracker()
        self._last_cwd: str = ""
        self.builtin_eager: dict[str, int] = {}
        self.builtin_deferred: dict[str, int] = {}
        self.mcp_eager: dict[str, tuple[str, int]] = {}
        self.mcp_deferred: dict[str, tuple[str, int]] = {}
        self.mcp_instructions: dict[str, int] = {}
        self.skills: dict[str, int] = {}
        self.skill_framing: int = 0
        self.agents: dict[str, int] = {}
        self.called_tools: set[str] = set()
        self.called_mcp_servers: set[str] = set()
        self.called_skills: set[str] = set()
        self.called_agents: set[str] = set()
        self.tool_search_looked_up_servers: set[str] = set()
        self._pending_tool_search: set[str] = set()
        self.req_states: dict[int, PrefixRequestState] = {}

    def _add_fixed(self, cls: str, value: Any) -> None:
        sized = _replay.size_content(value)
        if sized.total_tokens <= 0:
            return
        norm = sized.clean_text.strip() or f"media:{sized.media_blocks}:{sized.media_tokens}"
        h = _content_hash(f"{cls}:{norm}")
        if h not in self.seen_hashes:
            self.seen_hashes.add(h)
            tok = sized.total_tokens
            self.fixed_class_tokens[cls] += tok
            if cls == "system_prompt":
                self.sys_tracker.observe(sized.clean_text, tok, session_cwd=self._last_cwd)

    def _add_system_prompt(self, raw_value: Any, session_cwd: str = "") -> None:
        sized = _replay.size_content(raw_value)
        if sized.total_tokens <= 0:
            return
        norm = sized.clean_text.strip() or f"media:{sized.media_blocks}:{sized.media_tokens}"
        h = _content_hash(f"system_prompt:{norm}")
        if h not in self.seen_hashes:
            self.seen_hashes.add(h)
            tok = sized.total_tokens
            self.fixed_class_tokens["system_prompt"] += tok
            self.sys_tracker.observe(raw_value, tok, session_cwd=session_cwd or self._last_cwd)

    def _add_tool_def(self, tool: dict[str, Any]) -> None:
        name = str(tool.get("name") or "").strip()
        if not name:
            return
        tok = _replay.estimate_billed(_tool_text(tool))
        srv = _mcp_server(name)
        is_deferred = bool(tool.get("defer_loading"))
        if srv is not None:
            nsrv = _normalize_server(srv)
            if is_deferred:
                self.mcp_deferred[name] = (nsrv, min(tok, DEFERRED_MENU_TOKENS_PER_TOOL))
            else:
                self.mcp_eager[name] = (nsrv, max(tok, self.mcp_eager.get(name, (nsrv, 0))[1]))
                self.mcp_deferred.pop(name, None)
        elif is_deferred:
            self.builtin_deferred[name] = min(tok, DEFERRED_MENU_TOKENS_PER_TOOL)
        else:
            self.builtin_eager[name] = max(tok, self.builtin_eager.get(name, 0))
            self.builtin_deferred.pop(name, None)

    def _add_tools_container(self, tools_obj: Any) -> None:
        if isinstance(tools_obj, list):
            unstructured: list[Any] = []
            for item in tools_obj:
                if _is_tool_def(item):
                    self._add_tool_def(item)
                elif isinstance(item, dict) and isinstance(item.get("function"), dict) and isinstance(item["function"].get("name"), str):
                    self._add_tool_def(dict(item["function"], defer_loading=item.get("defer_loading")))
                elif isinstance(item, str) and item.strip():
                    name = item.strip()
                    srv = _mcp_server(name)
                    tok = _replay.estimate(name)
                    if srv is not None:
                        self.mcp_deferred.setdefault(name, (_normalize_server(srv), tok))
                    else:
                        self.builtin_deferred.setdefault(name, tok)
                else:
                    unstructured.append(item)
            if unstructured:
                self._add_fixed("system_prompt", _tool_text(unstructured))
        elif isinstance(tools_obj, str) and tools_obj.strip():
            self._add_fixed("system_prompt", tools_obj)

    def _record_skill_call(self, raw_name: str) -> None:
        if not isinstance(raw_name, str) or not raw_name.strip():
            return
        cleaned = raw_name.strip().lstrip("/")
        self.called_skills.add(cleaned)
        if ":" in cleaned:
            self.called_skills.add(cleaned.split(":", 1)[-1])

    def _scan_user_skills(self, text: str) -> None:
        for sk in _CMD_NAME_TAG_RE.findall(text):
            self._record_skill_call(sk)
        for sk in _SLASH_CMD_RE.findall(text):
            if sk in self.skills:
                self._record_skill_call(sk)

    def _record_tool_use(self, name: str, args: Any, call_id: Optional[str] = None) -> None:
        if not isinstance(name, str) or not name.strip():
            return
        clean = name.strip()
        if clean.startswith("functions."):
            clean = clean[len("functions."):]
        self.called_tools.add(clean)
        srv = _mcp_server(clean)
        if srv is not None:
            self.called_mcp_servers.add(_normalize_server(srv))
        if clean in ("ToolSearch", "tool_search_tool_regex", "tool_search_tool_bm25") and isinstance(call_id, str) and call_id:
            self._pending_tool_search.add(call_id)
        if clean == "Skill" and isinstance(args, dict):
            sk = args.get("skill") or args.get("name")
            if isinstance(sk, str):
                self._record_skill_call(sk)
        if clean in ("Agent", "Task") and isinstance(args, dict):
            ag = args.get("subagent_type") or args.get("agent")
            if isinstance(ag, str) and ag.strip():
                self.called_agents.add(ag.strip())

    def _snapshot(self, req_index: int) -> PrefixRequestState:
        cls_tok = {
            "system_prompt": self.fixed_class_tokens["system_prompt"],
            "developer_instructions": self.fixed_class_tokens["developer_instructions"],
            "session_start_hooks": self.fixed_class_tokens["session_start_hooks"],
            "builtin_tool_schemas": sum(self.builtin_eager.values()),
            "builtin_deferred_menu": sum(self.builtin_deferred.values()),
            "mcp_eager_schemas": sum(t for _, t in self.mcp_eager.values()),
            "mcp_deferred_menu": sum(t for _, t in self.mcp_deferred.values()),
            "mcp_instructions": sum(self.mcp_instructions.values()),
            "skill_listing": self.skill_framing + sum(self.skills.values()),
            "agent_listing": sum(self.agents.values()),
        }
        sys_parts, sys_dup, sys_bp, sys_comb = self.sys_tracker.snapshot()
        return PrefixRequestState(
            req_index, cls_tok, dict(self.builtin_eager), dict(self.builtin_deferred),
            dict(self.mcp_eager), dict(self.mcp_deferred), dict(self.mcp_instructions),
            dict(self.skills), self.skill_framing, dict(self.agents),
            sys_parts, sys_dup, sys_bp, sys_comb,
        )

    def _handle_attachment(self, attachment: dict[str, Any]) -> None:
        atype = attachment.get("type")
        if atype == "skill_listing":
            content = attachment.get("content")
            if isinstance(content, str) and content.strip():
                h = _content_hash("skill_listing:" + content)
                if h not in self.seen_hashes:
                    self.seen_hashes.add(h)
                    framing, parsed = _parse_skill_listing(content)
                    if attachment.get("isInitial") or not self.skills:
                        self.skill_framing, self.skills = framing, parsed
                    else:
                        for k, v in parsed.items():
                            self.skills[k] = max(v, self.skills.get(k, 0))
        elif atype == "deferred_tools_delta":
            for rem in attachment.get("removedNames") or ():
                if isinstance(rem, str):
                    self.mcp_deferred.pop(rem, None)
                    self.builtin_deferred.pop(rem, None)
            for line in attachment.get("addedLines") or ():
                if not isinstance(line, str) or not line.strip():
                    continue
                tname, tok = line.split(None, 1)[0].strip(), _replay.estimate(line)
                srv = _mcp_server(tname)
                if srv is not None and tname not in self.mcp_eager:
                    self.mcp_deferred[tname] = (_normalize_server(srv), tok)
                elif srv is None and tname and tname not in self.builtin_eager:
                    self.builtin_deferred[tname] = tok
            for item in attachment.get("surfacedDefinitions") or ():
                if not isinstance(item, dict):
                    continue
                defn = item.get("definition")
                if _is_tool_def(defn):
                    self._add_tool_def(defn)
                elif isinstance(defn, str) and defn.strip():
                    tname, tok = str(item.get("name") or ""), _replay.estimate(defn)
                    srv = _mcp_server(tname)
                    if srv is not None:
                        self.mcp_eager[tname] = (_normalize_server(srv), tok)
                        self.mcp_deferred.pop(tname, None)
                    elif tname:
                        self.builtin_eager[tname] = tok
                        self.builtin_deferred.pop(tname, None)
                    else:
                        self._add_fixed("system_prompt", defn)
        elif atype == "mcp_instructions_delta":
            for rem in attachment.get("removedNames") or ():
                if isinstance(rem, str):
                    self.mcp_instructions.pop(_normalize_server(rem), None)
            names, blocks = attachment.get("addedNames") or [], attachment.get("addedBlocks") or []
            if isinstance(names, list) and isinstance(blocks, list) and len(names) == len(blocks):
                for nm, blk in zip(names, blocks):
                    if isinstance(nm, str) and isinstance(blk, str) and blk.strip():
                        self.mcp_instructions[_normalize_server(nm)] = _replay.estimate_billed(blk)
            elif isinstance(blocks, list):
                for idx, blk in enumerate(blocks):
                    s_blk = _replay.size_content(blk)
                    if s_blk.total_tokens > 0:
                        self.mcp_instructions[f"__anon_{idx}"] = s_blk.total_tokens
        elif atype == "agent_listing_delta":
            for rem in attachment.get("removedNames") or ():
                if isinstance(rem, str):
                    self.agents.pop(rem.strip(), None)
            for line in attachment.get("addedLines") or ():
                if isinstance(line, str) and line.strip():
                    m = _AGENT_LINE_RE.match(line)
                    aname = m.group(1).strip() if m else f"__agent_{len(self.agents)}"
                    self.agents[aname] = _replay.estimate(line)
        elif atype == "instructions":
            for item in attachment.get("files") or ():
                if isinstance(item, dict) and item.get("content"):
                    self._add_fixed("developer_instructions", item["content"])
        elif atype == "hook_additional_context" and attachment.get("content") and attachment.get("hookEvent") == "SessionStart":
            self._add_fixed("session_start_hooks", attachment["content"])

    def on_row(self, row: dict[str, Any], raw_line: str, line_no: int, session_cwd: str) -> None:
        if session_cwd:
            self._last_cwd = session_cwd
        rtype = row.get("type")
        payload = row.get("payload") if isinstance(row.get("payload"), dict) else None
        attachment = row.get("attachment") if isinstance(row.get("attachment"), dict) else None

        if rtype == "attachment" and attachment:
            self._handle_attachment(attachment)
        if rtype == "system" and row.get("subtype") == "init":
            for fld in ("system", "system_prompt"):
                if row.get(fld):
                    self._add_system_prompt(row[fld], session_cwd=session_cwd)
            if row.get("tools"):
                self._add_tools_container(row["tools"])
        elif rtype in ("session_meta", "turn_context") and payload:
            if payload.get("base_instructions"):
                self._add_system_prompt(payload["base_instructions"], session_cwd=session_cwd)
            if payload.get("developer_instructions"):
                self._add_fixed("developer_instructions", _replay.render(payload["developer_instructions"]))
            if payload.get("tools"):
                self._add_tools_container(payload["tools"])

        for container in (row, row.get("message"), row.get("request"), attachment):
            if isinstance(container, dict) and container.get("tools") and not (rtype == "system" and row.get("subtype") == "init"):
                self._add_tools_container(container["tools"])
        if rtype != "system" and isinstance(row.get("system"), (str, list)) and row["system"]:
            self._add_system_prompt(row["system"], session_cwd=session_cwd)

        if rtype == "response_item" and payload:
            ptype = payload.get("type")
            if ptype == "message":
                role, txt = payload.get("role"), _replay.render(payload.get("content", ""))
                if role in ("developer", "system") and txt.strip():
                    self._add_fixed("developer_instructions", txt)
                elif role == "user" and txt.strip():
                    if any(txt.lstrip().startswith(p) for p in _CODEX_INJECTED_PREFIXES):
                        self._add_fixed("developer_instructions", txt)
                    self._scan_user_skills(txt)
            elif ptype in ("function_call", "custom_tool_call", "local_shell_call"):
                raw_name = str(payload.get("name") or ("shell" if ptype == "local_shell_call" else ""))
                raw_args = payload.get("arguments")
                args_obj: Any = raw_args if isinstance(raw_args, dict) else {}
                if isinstance(raw_args, str) and raw_args.strip():
                    try:
                        args_obj = json.loads(raw_args)
                    except ValueError:
                        args_obj = {}
                self._record_tool_use(raw_name, args_obj, payload.get("call_id"))

        if rtype == "user" and isinstance(row.get("message"), dict):
            ucontent = row["message"].get("content")
            if isinstance(ucontent, str):
                self._scan_user_skills(ucontent)
            elif isinstance(ucontent, list):
                for blk in ucontent:
                    if not isinstance(blk, dict):
                        continue
                    btype = blk.get("type")
                    if btype == "text" and isinstance(blk.get("text"), str):
                        self._scan_user_skills(blk["text"])
                    elif btype == "tool_result" and isinstance(blk.get("tool_use_id"), str) and blk["tool_use_id"] in self._pending_tool_search:
                        self._pending_tool_search.discard(blk["tool_use_id"])
                        for item in blk.get("content") if isinstance(blk.get("content"), list) else ():
                            if isinstance(item, dict):
                                srv = _mcp_server(str(item.get("tool_name") or item.get("name") or ""))
                                if srv is not None:
                                    self.tool_search_looked_up_servers.add(_normalize_server(srv))

        if rtype == "assistant" and isinstance(row.get("message"), dict):
            for blk in row["message"].get("content") if isinstance(row["message"].get("content"), list) else ():
                if isinstance(blk, dict) and blk.get("type") == "tool_use":
                    self._record_tool_use(str(blk.get("name") or ""), blk.get("input"), blk.get("id"))

    def on_request_created(self, rec: _billing.RequestRecord, row: dict[str, Any], pending: dict[str, Any]) -> None:
        self.req_states[rec.req_index] = self._snapshot(rec.req_index)

    def on_request_updated(self, rec: _billing.RequestRecord, row: dict[str, Any], pending: dict[str, Any]) -> None:
        if rec.req_index not in self.req_states:
            self.req_states[rec.req_index] = self._snapshot(rec.req_index)


def _request_prefix_multiplier(req: _billing.RequestRecord, card: dict[str, float], is_first: bool) -> float:
    inp = float(card.get("input") or 0.0)
    if inp <= 0.0:
        return 0.1
    if is_first or (req.cache_read == 0 and req.cache_write_total > 0):
        return _billing.oneshot_unit_mult(card, req.cache_class)[0]
    if req.cache_read > 0:
        return float(card.get("cache_read", 0.0)) / inp
    return 1.0 if req.fresh_input > 0 else float(card.get("cache_read", 0.0)) / inp


def _request_prefix_usd_per_token(req: _billing.RequestRecord, card: Optional[dict[str, float]], is_first: bool) -> tuple[float, float]:
    if not card or float(card.get("input") or 0.0) <= 0.0:
        return 0.0, 0.0
    mult = _request_prefix_multiplier(req, card, is_first)
    return mult, (mult * float(card["input"])) / 1_000_000.0


def _iter_transcript_paths(folder: Path) -> list[Path]:
    target = _replay.checked(folder)
    return [target] if target.is_file() else sorted(p for p in target.rglob("*.jsonl") if p.is_file())


def analyze_prefix_carry(folder: Path, *, top_n: int = 10) -> tuple[dict[str, Any], list[Path]]:
    """Analyze prefix carry cost and unused loaded tools across a transcript directory."""
    paths = _iter_transcript_paths(folder)
    if not paths:
        raise ValueError("no_transcripts")

    sessions_count = 0
    runtime_counts: Counter = Counter()
    all_sessions_reqs: list[list[_billing.RequestRecord]] = []
    req_totals = Counter()
    class_carried_tokens: Counter = Counter()
    class_carry_units = {c: 0.0 for c in PREFIX_CLASSES}
    class_unused_tokens: Counter = Counter()
    class_unused_units = {c: 0.0 for c in PREFIX_CLASSES}
    class_sess_tok: dict[str, list[int]] = {c: [] for c in PREFIX_CLASSES}
    class_sess_utok: dict[str, list[int]] = {c: [] for c in PREFIX_CLASSES}
    sys_acc = _sys_decomp.DecompositionAccumulator()
    totals = {k: 0.0 for k in (
        "pfx_tok", "pfx_u", "pfx_mc_u", "pfx_usd", "un_tok", "un_u", "un_mc_u", "un_usd", "act_u", "def_u",
    )}
    inv_counts = Counter()
    builtin_loaded, builtin_called, builtin_unused_cnt = Counter(), Counter(), Counter()
    builtin_unused_u: dict[str, float] = {}
    anon_mcp_agg: dict[str, dict[str, Any]] = {}
    per_session_rows: list[dict[str, Any]] = []

    for path in paths:
        obs = PrefixObserver()
        sess = _sess.parse_session(path, observer=obs)
        if not sess.requests and not sess.calls:
            continue
        sessions_count += 1
        rt = sess.runtime if sess.runtime in ("claude", "codex") else "unknown"
        runtime_counts[rt] += 1
        all_sessions_reqs.append(sess.requests)
        sess_ref_bill = float(_billing.aggregate_billing([sess.requests])["reference_units"]["total"])
        final = obs._snapshot(-1)

        called_tools = set(obs.called_tools)
        called_servers = set(obs.called_mcp_servers) | set(obs.tool_search_looked_up_servers)
        loaded_builtin = set(final.builtin_eager) | set(final.builtin_deferred)
        nc_builtin_all = sorted(t for t in loaded_builtin if t not in called_tools)
        nc_known_builtin = [t for t in nc_builtin_all if t in KNOWN_BUILTIN_TOOLS]
        custom_unused = len(nc_builtin_all) - len(nc_known_builtin)
        inv_counts["custom_non_mcp"] += custom_unused

        for t in loaded_builtin & KNOWN_BUILTIN_TOOLS:
            builtin_loaded[t] += 1
            (builtin_called if t in called_tools else builtin_unused_cnt)[t] += 1

        loaded_mcp_tools = set(final.mcp_eager) | set(final.mcp_deferred)
        srv_tools: dict[str, set[str]] = {}
        srv_eager, srv_def = set(), set()
        for tname, (nsrv, _) in final.mcp_eager.items():
            srv_tools.setdefault(nsrv, set()).add(tname)
            srv_eager.add(nsrv)
        for tname, (nsrv, _) in final.mcp_deferred.items():
            srv_tools.setdefault(nsrv, set()).add(tname)
            srv_def.add(nsrv)
        for nsrv in final.mcp_instructions:
            srv_tools.setdefault(nsrv, set())

        loaded_servers = set(srv_tools)
        used_servers = loaded_servers & called_servers
        unused_servers = loaded_servers - used_servers
        used_mcp_tools = loaded_mcp_tools & called_tools
        unused_mcp_tools = loaded_mcp_tools - used_mcp_tools

        loaded_skills = set(final.skills)
        used_skills = {s for s in loaded_skills if s in obs.called_skills or (":" in s and s.split(":", 1)[-1] in obs.called_skills)}
        unused_skills = loaded_skills - used_skills
        loaded_agents = set(final.agents)
        used_agents = loaded_agents & obs.called_agents
        unused_agents = loaded_agents - used_agents

        for k, v in (
            ("mcp_srv_l", len(loaded_servers)), ("mcp_srv_c", len(used_servers)), ("mcp_srv_u", len(unused_servers)),
            ("mcp_tl_l", len(loaded_mcp_tools)), ("mcp_tl_c", len(used_mcp_tools)), ("mcp_tl_u", len(unused_mcp_tools)),
            ("mcp_eg_u", len(set(final.mcp_eager) - used_mcp_tools)),
            ("mcp_df_u", len(set(final.mcp_deferred) - used_mcp_tools)),
            ("sk_l", len(loaded_skills)), ("sk_c", len(used_skills)), ("sk_u", len(unused_skills)),
            ("ag_l", len(loaded_agents)), ("ag_c", len(used_agents)), ("ag_u", len(unused_agents)),
        ):
            inv_counts[k] += v

        sess_cu = {c: 0.0 for c in PREFIX_CLASSES}
        sess_uu = {c: 0.0 for c in PREFIX_CLASSES}
        sess_pfx_tok, sess_pfx_u, sess_un_u, sess_act_u, sess_def_u = 0, 0.0, 0.0, 0.0, 0.0
        sess_srv_u: dict[str, float] = {}
        sess_srv_def_u: dict[str, float] = {}
        seen_first, sess_reqs_u = False, 0

        for req in sess.requests:
            req_totals["total"] += 1
            if not req.has_usage:
                continue
            req_totals["usage"] += 1
            sess_reqs_u += 1
            if req.cache_read > 0:
                req_totals["cr"] += 1
            is_first = not seen_first
            seen_first = True

            st = obs.req_states.get(req.req_index, final)
            ref_m = _request_prefix_multiplier(req, _billing._REF_CARD, is_first)
            sys_acc.add_request(st, ref_m)
            mc_m, usd_pt = _request_prefix_usd_per_token(req, _billing.resolve_model_card(req.raw_model, req.full_input), is_first)

            req_tot = 0
            for cls in PREFIX_CLASSES:
                tok = st.class_tokens[cls]
                if tok > 0:
                    req_tot += tok
                    u = tok * ref_m
                    sess_cu[cls] += u
                    class_carried_tokens[cls] += tok
                    class_carry_units[cls] += u

            sess_pfx_tok += req_tot
            sess_pfx_u += req_tot * ref_m
            totals["pfx_tok"] += req_tot
            totals["pfx_u"] += req_tot * ref_m
            totals["pfx_mc_u"] += req_tot * mc_m
            totals["pfx_usd"] += req_tot * usd_pt

            ru = {c: 0 for c in PREFIX_CLASSES}
            for tname, tok in st.builtin_eager.items():
                if tname not in called_tools:
                    ru["builtin_tool_schemas"] += tok
                    if tname in KNOWN_BUILTIN_TOOLS:
                        builtin_unused_u[tname] = builtin_unused_u.get(tname, 0.0) + tok * ref_m
            for tname, tok in st.builtin_deferred.items():
                if tname not in called_tools:
                    ru["builtin_deferred_menu"] += tok
                    if tname in KNOWN_BUILTIN_TOOLS:
                        builtin_unused_u[tname] = builtin_unused_u.get(tname, 0.0) + tok * ref_m
            for tname, (nsrv, tok) in st.mcp_eager.items():
                if tname not in called_tools:
                    ru["mcp_eager_schemas"] += tok
                if nsrv in unused_servers:
                    sess_srv_u[nsrv] = sess_srv_u.get(nsrv, 0.0) + tok * ref_m
                    dd = max(0, tok - DEFERRED_MENU_TOKENS_PER_TOOL)
                    if dd > 0:
                        du = dd * ref_m
                        sess_def_u += du
                        sess_srv_def_u[nsrv] = sess_srv_def_u.get(nsrv, 0.0) + du
            for tname, (nsrv, tok) in st.mcp_deferred.items():
                if tname not in called_tools:
                    ru["mcp_deferred_menu"] += tok
                if nsrv in unused_servers:
                    sess_srv_u[nsrv] = sess_srv_u.get(nsrv, 0.0) + tok * ref_m
            for nsrv, tok in st.mcp_instructions.items():
                if nsrv in unused_servers:
                    ru["mcp_instructions"] += tok
                    sess_srv_u[nsrv] = sess_srv_u.get(nsrv, 0.0) + tok * ref_m
            for sname, tok in st.skills.items():
                if sname in unused_skills:
                    ru["skill_listing"] += tok
            for aname, tok in st.agents.items():
                if aname in unused_agents:
                    ru["agent_listing"] += tok

            req_un = 0
            for cls, utok in ru.items():
                if utok > 0:
                    req_un += utok
                    uu = utok * ref_m
                    sess_uu[cls] += uu
                    class_unused_tokens[cls] += utok
                    class_unused_units[cls] += uu

            req_act = (
                sum(tok for _, (nsrv, tok) in st.mcp_eager.items() if nsrv in unused_servers)
                + sum(tok for _, (nsrv, tok) in st.mcp_deferred.items() if nsrv in unused_servers)
                + ru["mcp_instructions"] + ru["skill_listing"] + ru["agent_listing"]
            )
            sess_un_u += req_un * ref_m
            sess_act_u += req_act * ref_m
            totals["un_tok"] += req_un
            totals["un_u"] += req_un * ref_m
            totals["un_mc_u"] += req_un * mc_m
            totals["un_usd"] += req_un * usd_pt
            totals["act_u"] += req_act * ref_m

        totals["def_u"] += sess_def_u

        final_utok = {
            "system_prompt": 0, "developer_instructions": 0, "session_start_hooks": 0,
            "builtin_tool_schemas": sum(t for n, t in final.builtin_eager.items() if n not in called_tools),
            "builtin_deferred_menu": sum(t for n, t in final.builtin_deferred.items() if n not in called_tools),
            "mcp_eager_schemas": sum(t for n, (_, t) in final.mcp_eager.items() if n not in called_tools),
            "mcp_deferred_menu": sum(t for n, (_, t) in final.mcp_deferred.items() if n not in called_tools),
            "mcp_instructions": sum(t for s, t in final.mcp_instructions.items() if s in unused_servers),
            "skill_listing": sum(t for s, t in final.skills.items() if s in unused_skills),
            "agent_listing": sum(t for a, t in final.agents.items() if a in unused_agents),
        }
        for cls in PREFIX_CLASSES:
            class_sess_tok[cls].append(final.class_tokens[cls])
            class_sess_utok[cls].append(final_utok[cls])
        sys_acc.add_session(final, obs.sys_tracker.duplicate_paragraphs_total)

        for nsrv in loaded_servers:
            skey = hashlib.sha256(nsrv.encode("utf-8")).hexdigest()[:16]
            e = anon_mcp_agg.setdefault(skey, {
                "sessions_loaded": 0, "sessions_never_called": 0, "tools_loaded": 0, "tools_called": 0,
                "eager_seen": False, "deferred_seen": False, "prefix_tokens": [], "instruction_tokens": [],
                "unused_carry_units": 0.0, "deferral_savable_units": 0.0,
            })
            e["sessions_loaded"] += 1
            e["sessions_never_called"] += int(nsrv in unused_servers)
            e["tools_loaded"] = max(e["tools_loaded"], len(srv_tools.get(nsrv, set())))
            e["tools_called"] += sum(1 for t in srv_tools.get(nsrv, set()) if t in called_tools)
            e["eager_seen"] = e["eager_seen"] or (nsrv in srv_eager)
            e["deferred_seen"] = e["deferred_seen"] or (nsrv in srv_def)
            e["prefix_tokens"].append(
                sum(t for _, (s, t) in final.mcp_eager.items() if s == nsrv)
                + sum(t for _, (s, t) in final.mcp_deferred.items() if s == nsrv)
            )
            e["instruction_tokens"].append(final.mcp_instructions.get(nsrv, 0))
            e["unused_carry_units"] += sess_srv_u.get(nsrv, 0.0)
            e["deferral_savable_units"] += sess_srv_def_u.get(nsrv, 0.0)

        per_session_rows.append({
            "session_ordinal": sessions_count, "runtime": rt, "requests_with_usage": sess_reqs_u,
            "reference_bill_units": round(sess_ref_bill, 2),
            "prefix_tokens_final": sum(final.class_tokens.values()),
            "prefix_carried_tokens": sess_pfx_tok, "prefix_carry_units": round(sess_pfx_u, 2),
            "unused_prefix_carry_units": round(sess_un_u, 2),
            "actionable_unused_units": round(sess_act_u, 2),
            "eager_mcp_deferral_units": round(sess_def_u, 2),
            "component_tokens": dict(final.class_tokens),
            "component_carry_units": {c: round(sess_cu[c], 2) for c in PREFIX_CLASSES},
            "component_unused_units": {c: round(sess_uu[c], 2) for c in PREFIX_CLASSES},
            "system_prompt_parts": dict(final.sys_parts),
            "system_prompt_dup_tokens": final.sys_dup,
            "system_prompt_bp_tokens": final.sys_bp,
            "system_prompt_combined_tokens": final.sys_comb,
            "never_called_builtin_tools": nc_known_builtin,
            "custom_non_mcp_never_called_count": custom_unused,
            "mcp_servers_loaded": len(loaded_servers), "mcp_servers_called": len(used_servers),
            "mcp_servers_never_called": len(unused_servers), "mcp_tools_loaded": len(loaded_mcp_tools),
            "mcp_tools_called": len(used_mcp_tools), "mcp_tools_never_called": len(unused_mcp_tools),
            "skills_loaded": len(loaded_skills), "skills_called": len(used_skills),
            "skills_never_called": len(unused_skills), "agents_loaded": len(loaded_agents),
            "agents_called": len(used_agents), "agents_never_called": len(unused_agents),
        })

    if sessions_count == 0:
        raise ValueError("no_nonempty_sessions")

    bill = _billing.aggregate_billing(all_sessions_reqs)
    ref_bill = float(bill["reference_units"]["total"])
    mc_bill = bill["model_card_pricing"]

    by_class = {
        cls: {
            "tokens_median_per_session": int(round(statistics.median(class_sess_tok[cls]))) if class_sess_tok[cls] else 0,
            "tokens_max_per_session": max(class_sess_tok[cls]) if class_sess_tok[cls] else 0,
            "carried_tokens": int(class_carried_tokens[cls]),
            "carry_units": round(class_carry_units[cls], 2),
            "units_per_session": round(class_carry_units[cls] / sessions_count, 2),
            "pct_of_prefix_units": _pct(class_carry_units[cls], totals["pfx_u"]),
            "pct_of_reference_bill": _pct(class_carry_units[cls], ref_bill),
            "unused_tokens_median_per_session": int(round(statistics.median(class_sess_utok[cls]))) if class_sess_utok[cls] else 0,
            "unused_carried_tokens": int(class_unused_tokens[cls]),
            "unused_carry_units": round(class_unused_units[cls], 2),
            "unused_units_per_session": round(class_unused_units[cls] / sessions_count, 2),
            "unused_pct_of_class_units": _pct(class_unused_units[cls], class_carry_units[cls]),
        }
        for cls in PREFIX_CLASSES
    }

    builtin_ranking = [
        {
            "tool": t, "sessions_loaded": builtin_loaded[t], "sessions_called": builtin_called[t],
            "sessions_never_called": builtin_unused_cnt[t],
            "never_called_rate_pct": _pct(builtin_unused_cnt[t], builtin_loaded[t]),
            "unused_carry_units": round(builtin_unused_u.get(t, 0.0), 2),
            "unused_units_per_session": round(builtin_unused_u.get(t, 0.0) / sessions_count, 2),
        }
        for t in sorted(builtin_loaded, key=lambda x: (-builtin_unused_u.get(x, 0.0), -builtin_unused_cnt[x], x))[:top_n]
    ]

    ranked_mcp = sorted(
        (v for v in anon_mcp_agg.values() if v["sessions_never_called"] > 0),
        key=lambda v: (-v["unused_carry_units"], -v["deferral_savable_units"], -v["sessions_never_called"]),
    )[:top_n]
    top_unused_mcp_anon = [
        {
            "rank": idx,
            "loading_mode": "mixed" if (e["eager_seen"] and e["deferred_seen"]) else ("eager" if e["eager_seen"] else "deferred"),
            "sessions_loaded": e["sessions_loaded"], "sessions_never_called": e["sessions_never_called"],
            "tools_loaded": e["tools_loaded"], "tools_called": e["tools_called"],
            "prefix_tokens_median": int(round(statistics.median(e["prefix_tokens"]))),
            "instruction_tokens_median": int(round(statistics.median(e["instruction_tokens"]))),
            "unused_carry_units": round(e["unused_carry_units"], 2),
            "unused_units_per_session": round(e["unused_carry_units"] / sessions_count, 2),
            "deferral_savable_units": round(e["deferral_savable_units"], 2),
        }
        for idx, e in enumerate(ranked_mcp, 1)
    ]

    report: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION, "aggregates_only": True,
        "estimator": "estimate_tokens_3.3_ascii_1.0_cjk",
        "deferred_menu_tokens_per_tool": DEFERRED_MENU_TOKENS_PER_TOOL,
        "corpus": {
            "sessions": sessions_count,
            "sessions_by_runtime": {k: runtime_counts[k] for k in sorted(runtime_counts)},
            "requests_total": req_totals["total"], "requests_with_usage": req_totals["usage"],
            "requests_with_cache_read": req_totals["cr"],
            "reference_bill_units": round(ref_bill, 2),
            "model_card_units_total": round(float(mc_bill["units_total"]), 2),
            "model_card_cost_usd_total": round(float(mc_bill["cost_usd_total"]), 4),
        },
        "prefix_summary": {
            "total_prefix_carried_tokens": int(totals["pfx_tok"]),
            "mean_prefix_tokens_per_request": round(totals["pfx_tok"] / req_totals["usage"], 2) if req_totals["usage"] else 0.0,
            "total_prefix_carry_units": round(totals["pfx_u"], 2),
            "mean_prefix_units_per_session": round(totals["pfx_u"] / sessions_count, 2),
            "prefix_pct_of_reference_bill": _pct(totals["pfx_u"], ref_bill),
            "total_prefix_model_card_units": round(totals["pfx_mc_u"], 2),
            "total_prefix_cost_usd": round(totals["pfx_usd"], 4),
        },
        "unused_summary": {
            "unused_carried_tokens": int(totals["un_tok"]),
            "unused_carry_units": round(totals["un_u"], 2),
            "unused_units_per_session": round(totals["un_u"] / sessions_count, 2),
            "unused_pct_of_prefix_units": _pct(totals["un_u"], totals["pfx_u"]),
            "unused_pct_of_reference_bill": _pct(totals["un_u"], ref_bill),
            "unused_model_card_units": round(totals["un_mc_u"], 2),
            "unused_cost_usd": round(totals["un_usd"], 4),
            "actionable_unused_carry_units": round(totals["act_u"], 2),
            "actionable_unused_units_per_session": round(totals["act_u"] / sessions_count, 2),
            "actionable_unused_pct_of_bill": _pct(totals["act_u"], ref_bill),
            "eager_mcp_deferral_savable_units": round(totals["def_u"], 2),
            "eager_mcp_deferral_units_per_session": round(totals["def_u"] / sessions_count, 2),
            "eager_mcp_deferral_pct_of_bill": _pct(totals["def_u"], ref_bill),
            "theoretical_oracle_ceiling_units": round(totals["un_u"], 2),
            "theoretical_oracle_ceiling_pct_of_bill": _pct(totals["un_u"], ref_bill),
            "actionable_zero_loss_ceiling_units": round(totals["act_u"], 2),
            "actionable_zero_loss_ceiling_pct_of_bill": _pct(totals["act_u"], ref_bill),
        },
        "by_component_class": by_class,
        "system_prompt_decomposition": sys_acc.build_report(
            sessions_count=sessions_count, sys_carry_units=class_carry_units["system_prompt"], ref_bill=ref_bill,
        ),
        "never_called_summary": {
            "builtin_tools_loaded_sessions": len(builtin_loaded),
            "builtin_tools_never_called_ranking": builtin_ranking,
            "custom_non_mcp_never_called_instances": inv_counts["custom_non_mcp"],
            "mcp_servers_loaded_total": inv_counts["mcp_srv_l"],
            "mcp_servers_called_total": inv_counts["mcp_srv_c"],
            "mcp_servers_never_called_total": inv_counts["mcp_srv_u"],
            "mcp_tools_loaded_total": inv_counts["mcp_tl_l"],
            "mcp_tools_called_total": inv_counts["mcp_tl_c"],
            "mcp_tools_never_called_total": inv_counts["mcp_tl_u"],
            "mcp_eager_tools_never_called_total": inv_counts["mcp_eg_u"],
            "mcp_deferred_tools_never_called_total": inv_counts["mcp_df_u"],
            "skills_loaded_total": inv_counts["sk_l"],
            "skills_called_total": inv_counts["sk_c"],
            "skills_never_called_total": inv_counts["sk_u"],
            "agents_loaded_total": inv_counts["ag_l"],
            "agents_called_total": inv_counts["ag_c"],
            "agents_never_called_total": inv_counts["ag_u"],
            "top_unused_mcp_servers_anon": top_unused_mcp_anon,
        },
        "per_session": per_session_rows,
        "privacy_self_check": "passed",
    }
    return report, paths


def format_prefix_carry_report(report: dict[str, Any]) -> str:
    """Render privacy-safe human-readable summary with zero path separators."""
    c, ps, us, nc = report["corpus"], report["prefix_summary"], report["unused_summary"], report["never_called_summary"]
    lines = [
        "Prefix Carry Oracle (aggregates only)",
        f"Corpus: sessions={c['sessions']} ({c['sessions_by_runtime']}), "
        f"requests_with_usage={c['requests_with_usage']}, requests_with_cache_read={c['requests_with_cache_read']}, "
        f"reference_bill_units={c['reference_bill_units']:.2f}",
        f"Always-Loaded Prefix: carried_tokens={ps['total_prefix_carried_tokens']}, "
        f"mean_tok_per_req={ps['mean_prefix_tokens_per_request']:.2f}, carry_units={ps['total_prefix_carry_units']:.2f} "
        f"({ps['mean_prefix_units_per_session']:.2f} units per session, {ps['prefix_pct_of_reference_bill']:.2f}% of bill, "
        f"usd={ps['total_prefix_cost_usd']:.4f})",
        f"Unused Prefix Ceiling: total_unused_units={us['unused_carry_units']:.2f} "
        f"({us['unused_units_per_session']:.2f} units per session, {us['unused_pct_of_prefix_units']:.2f}% of prefix, "
        f"{us['unused_pct_of_reference_bill']:.2f}% of bill)",
        f"Actionable Zero-Loss Ceiling (unused MCP + skills + agents): units={us['actionable_unused_carry_units']:.2f} "
        f"({us['actionable_unused_units_per_session']:.2f} units per session, {us['actionable_unused_pct_of_bill']:.2f}% of bill)",
        f"Eager MCP Deferral Ceiling (Tool Search): units={us['eager_mcp_deferral_savable_units']:.2f} "
        f"({us['eager_mcp_deferral_units_per_session']:.2f} units per session, {us['eager_mcp_deferral_pct_of_bill']:.2f}% of bill)",
        "", "Prefix by Component Class:",
    ]
    for cls in PREFIX_CLASSES:
        r = report["by_component_class"][cls]
        lines.append(
            f"  {cls:24} med_tok={r['tokens_median_per_session']:6} carry_u={r['carry_units']:11.2f} "
            f"({r['pct_of_reference_bill']:5.2f}% bill) unused_u={r['unused_carry_units']:11.2f} "
            f"({r['unused_units_per_session']:9.2f} per sess)"
        )
    if "system_prompt_decomposition" in report:
        lines.extend(_sys_decomp.format_decomposition_lines(report["system_prompt_decomposition"]))
    lines.extend([
        "", "Never-Called Inventory Across Sessions:",
        f"  MCP servers: loaded={nc['mcp_servers_loaded_total']}, called={nc['mcp_servers_called_total']}, never_called={nc['mcp_servers_never_called_total']}",
        f"  MCP tools:   loaded={nc['mcp_tools_loaded_total']}, called={nc['mcp_tools_called_total']}, never_called={nc['mcp_tools_never_called_total']} "
        f"(eager={nc['mcp_eager_tools_never_called_total']}, deferred={nc['mcp_deferred_tools_never_called_total']})",
        f"  Skills:      loaded={nc['skills_loaded_total']}, called={nc['skills_called_total']}, never_called={nc['skills_never_called_total']}",
        f"  Agents:      loaded={nc['agents_loaded_total']}, called={nc['agents_called_total']}, never_called={nc['agents_never_called_total']}",
    ])
    if nc["builtin_tools_never_called_ranking"]:
        lines.append("  Top Built-in Tools Never Called:")
        lines.extend(
            f"    {r['tool']:22} loaded={r['sessions_loaded']:3} never_called={r['sessions_never_called']:3} "
            f"({r['never_called_rate_pct']:5.1f}%) unused_u={r['unused_carry_units']:10.2f}"
            for r in nc["builtin_tools_never_called_ranking"]
        )
    if nc["top_unused_mcp_servers_anon"]:
        lines.append("  Top Unused MCP Servers (anonymized):")
        lines.extend(
            f"    rank={r['rank']:2} mode={r['loading_mode']:8} sess_unused={r['sessions_never_called']:3} of {r['sessions_loaded']:3} "
            f"tools={r['tools_loaded']:3} pfx_med={r['prefix_tokens_median']:5} instr_med={r['instruction_tokens_median']:5} "
            f"unused_u={r['unused_carry_units']:10.2f} defer_u={r['deferral_savable_units']:10.2f}"
            for r in nc["top_unused_mcp_servers_anon"]
        )
    lines.extend(["", "Per-Session Summary (ordinals only):"])
    lines.extend(
        f"  sess={s['session_ordinal']:3} rt={s['runtime']:6} reqs={s['requests_with_usage']:4} "
        f"pfx_tok={s['prefix_tokens_final']:6} pfx_u={s['prefix_carry_units']:10.2f} "
        f"unused_u={s['unused_prefix_carry_units']:10.2f} actionable_u={s['actionable_unused_units']:10.2f} "
        f"mcp_unused={s['mcp_servers_never_called']}-{s['mcp_servers_loaded']} "
        f"skills_unused={s['skills_never_called']}-{s['skills_loaded']}"
        for s in report["per_session"]
    )
    lines.append(f"Privacy self-check: {report['privacy_self_check']}")
    return "\n".join(lines) + "\n"


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Privacy-safe prefix carry cost and unused loaded tools oracle.")
    parser.add_argument("folder", type=Path, help="Approved exported transcript directory.")
    parser.add_argument("--aggregates-only", action="store_true")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--top", type=int, default=10)
    args = parser.parse_args(argv)

    try:
        report, paths = analyze_prefix_carry(args.folder, top_n=max(1, args.top))
        rendered = (json.dumps(report, indent=2, sort_keys=True) + "\n") if args.json else format_prefix_carry_report(report)
        _fmt.privacy_self_check(rendered, report, paths, allowed_strings=ALLOWED_REPORT_STRINGS, check_short=True)
    except _fmt.PrivacyCheckError:
        sys.stderr.write("oracle-prefix-carry: privacy_self_check_failed\n")
        return 4
    except Exception:
        sys.stderr.write("oracle-prefix-carry: evaluation_failed\n")
        return 2

    sys.stdout.write(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
