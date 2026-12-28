"""Shared usage-evidence recognition: slash commands, identity, indirect use, MCP, plugins.

Governing rule: a false "unused" is a quality loss and must never reach an
archive or disable proposal. Ambiguity protects every plausible match.
Mere inventory listings (skill_listing) and pasted prose examples do not count.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

# Tag patterns for Claude Code slash-command wrappers (any tag order, optional args).
_COMMAND_TAG_RE = re.compile(r"\s*<command-(message|name|args)>")
_HARNESS_PREFIX_RE = re.compile(
    r"^\s*<(system-reminder|local-command-caveat)>.*?</\1>\s*",
    re.DOTALL,
)
_CMD_NAME_TOKEN_RE = re.compile(r"^/?([A-Za-z0-9][A-Za-z0-9:_+./-]*)$")
_RAW_SLASH_RE = re.compile(r"^/([A-Za-z0-9][A-Za-z0-9:_+.-]*)(?:(?:\s+(.*))|$)", re.DOTALL)
_RAW_SLASH_SUBDIR_RE = re.compile(
    r"^/([A-Za-z0-9][A-Za-z0-9:_-]*/[A-Za-z0-9][A-Za-z0-9_.-]*)(?:(?:\s+(.*))|$)",
    re.DOTALL,
)

# Indirect skill use markers (never match skill_listing or pasted prose).
_SKILL_PATH_RE = re.compile(
    r"(?:^|[\s\"'(=:])(?:[^\s\"'<>|;]*?[/\\])?skills[/\\]([A-Za-z0-9_.-]+)[/\\]"
    r"(?:SKILL\.md|scripts[/\\]|references[/\\]|assets[/\\]|hooks[/\\]|[^\s\"'<>|;]+\.(?:py|sh|bash|zsh|js|ts|mjs|cjs|md))",
    re.IGNORECASE,
)
_BASE_DIR_SKILL_RE = re.compile(
    r"Base directory for this skill:\s*[^\n]*?[/\\]skills[/\\]([A-Za-z0-9_.-]+)(?:[/\\\s]|$)",
    re.IGNORECASE,
)
_RESULT_LAUNCH_RE = re.compile(
    r"(?:Launching skill|Successfully loaded skill):\s*([A-Za-z0-9:_+.-]+)",
    re.IGNORECASE,
)
_SKILL_XML_TAG_RE = re.compile(r"<skill-name>\s*([A-Za-z0-9:_+.-]+)\s*</skill-name>")
_FRONTMATTER_NAME_RE = re.compile(r"^\s*---\s*\r?\n[\s\S]{0,1500}?\r?\nname:\s*['\"]?([A-Za-z0-9:_+.-]+)['\"]?", re.MULTILINE)

# MCP tool / query / prompt patterns.
_MCP_TOOL_RE = re.compile(r"^mcp__([A-Za-z0-9_.:-]+?)__([A-Za-z0-9_.:-]+)$")
_MCP_EMBEDDED_RE = re.compile(r"\bmcp__([A-Za-z0-9_.:-]+?)__[A-Za-z0-9_.:-]+")
_MCP_RESOURCE_TOOLS = frozenset({"ListMcpResourcesTool", "ReadMcpResourceTool", "list_mcp_resources", "read_mcp_resource"})
_TOOL_SEARCH_NAMES = frozenset({"ToolSearch", "tool_search_tool_regex", "tool_search_tool_bm25"})
_READ_FILE_TOOLS = frozenset({"Read", "View", "Edit", "Write", "MultiEdit", "Grep", "Glob"})
_SHELL_TOOLS = frozenset({"Bash", "Shell", "PowerShell", "exec_command"})

DEFAULT_LOCAL_COMMANDS = frozenset({
    "clear", "compact", "help", "exit", "quit", "model", "status", "cost",
    "context", "mcp", "hooks", "memory", "config", "permissions", "login",
    "logout", "doctor", "bug", "init", "resume", "rewind", "rename", "export",
    "vim", "terminal-setup", "release-notes", "stats", "usage", "skills",
    "agents", "plugins", "plugin", "plan", "fast", "effort", "add-dir",
})


def mcp_match_key(name: Any) -> str:
    """Canonical MCP server comparison key across dash/underscore/case variants."""
    if not isinstance(name, str):
        return ""
    return re.sub(r"[^a-z0-9]", "", name.lower())


def mcp_server_from_tool(tool_name: Any) -> Optional[str]:
    """Extract raw MCP server segment from mcp__<server>__<tool>, or None."""
    if not isinstance(tool_name, str):
        return None
    m = _MCP_TOOL_RE.match(tool_name)
    return m.group(1) if m else None


def normalize_ident(name: Any) -> str:
    """Normalized skill/command identifier for ambiguity-safe matching."""
    if not isinstance(name, str):
        return ""
    return re.sub(r"[^a-z0-9:]", "", name.strip().lower())


def _strip_harness_prefixes(text: str) -> str:
    cur = text.lstrip()
    for _ in range(8):
        m = _HARNESS_PREFIX_RE.match(cur)
        if not m:
            break
        cur = cur[m.end():].lstrip()
    return cur


def _leading_user_text_blocks(message: Any) -> List[str]:
    """Return leading human-authored text blocks of a user message.

    Stops at the first non-text block (e.g., tool_result), so tool outputs
    echoing a slash command are never treated as user-typed invocations.
    """
    content = message.get("content") if isinstance(message, dict) else message
    if isinstance(content, str):
        return [content]
    if isinstance(content, list):
        blocks: List[str] = []
        for block in content:
            if isinstance(block, str):
                blocks.append(block)
            elif isinstance(block, dict) and block.get("type") == "text":
                txt = block.get("text")
                if isinstance(txt, str):
                    blocks.append(txt)
            else:
                break
        return blocks
    return []


def parse_command_xml(text: str) -> Optional[Tuple[str, str]]:
    """Parse a complete <command-*> XML wrapper in any tag order (args optional)."""
    cleaned = _strip_harness_prefixes(text)
    if not cleaned.startswith("<command-"):
        return None
    fields: Dict[str, str] = {}
    pos = 0
    while pos < len(cleaned):
        if not cleaned[pos:].strip():
            break
        tag = _COMMAND_TAG_RE.match(cleaned, pos)
        if tag is None or tag.group(1) in fields:
            return None
        tag_name = tag.group(1)
        close = "</command-" + tag_name + ">"
        end = cleaned.find(close, tag.end())
        if end < 0:
            return None
        fields[tag_name] = cleaned[tag.end():end]
        pos = end + len(close)
    raw_name = (fields.get("name") or "").strip()
    if not raw_name:
        return None
    m = _CMD_NAME_TOKEN_RE.match(raw_name)
    if not m:
        return None
    return m.group(1), (fields.get("args") or "").strip()


def extract_slash_commands(record: Dict[str, Any], known_subdir_commands: Optional[Set[str]] = None) -> List[Tuple[str, str]]:
    """Shared slash-command recognizer for all supported Claude Code formats.

    Recognizes:
      1. <command-name>/cmd</command-name><command-args>...</command-args>
      2. <command-name>/cmd</command-name> (omitted empty args)
      3. <command-message>...</command-message> + <command-name> + optional <command-args>
      4. Split text blocks carrying the command wrapper across consecutive blocks
      5. Raw /cmd [args] at the start of a human user turn (excluding filesystem paths)
    """
    if not isinstance(record, dict) or record.get("type") != "user":
        return []
    if record.get("isMeta") or record.get("isCompactSummary"):
        return []
    msg = record.get("message")
    blocks = _leading_user_text_blocks(msg if isinstance(msg, dict) else record)
    if not blocks:
        return []

    # Try combined text across leading text blocks first (handles split wrappers).
    combined = "\n".join(b for b in blocks if b.strip())
    if not combined:
        return []

    xml_hit = parse_command_xml(combined)
    if xml_hit is not None:
        return [xml_hit]

    # Also check individual leading blocks after stripping harness blocks (e.g.
    # block 0 is <system-reminder>, block 1 is <command-name>/review</command-name>).
    stripped_blocks = [_strip_harness_prefixes(b) for b in blocks]
    non_empty = [b for b in stripped_blocks if b]
    if not non_empty:
        return []
    if len(non_empty) > 1:
        xml_joined = parse_command_xml("\n".join(non_empty))
        if xml_joined is not None:
            return [xml_joined]
    xml_first = parse_command_xml(non_empty[0])
    if xml_first is not None:
        return [xml_first]

    # Raw /command at start of the human turn.
    first = non_empty[0]
    if first.startswith("/") and not first.startswith("//"):
        # Avoid Unix paths like /Users/foo/bar unless it matches a known subdir command.
        m_sub = _RAW_SLASH_SUBDIR_RE.match(first)
        if m_sub and known_subdir_commands and m_sub.group(1) in known_subdir_commands:
            return [(m_sub.group(1), (m_sub.group(2) or "").strip())]
        m_raw = _RAW_SLASH_RE.match(first)
        if m_raw:
            token = m_raw.group(1)
            # Reject if immediately followed by '/' (path prefix like /etc/hosts)
            after_pos = 1 + len(token)
            if after_pos < len(first) and first[after_pos] == "/":
                return []
            return [(token, (m_raw.group(2) or "").strip())]
    return []


def unwrap_command_task_text(
    text: str,
    local_commands: Iterable[str],
    resolve_skill_fn: Callable[[str], Optional[str]],
) -> str:
    """Unwrap a slash command wrapper for continuity/task extraction using the shared parser."""
    parsed = parse_command_xml(text)
    if parsed is None:
        return ""
    name, args = parsed
    if name.lower() in ("compact", "clear"):
        return ""
    if not args and name.lower() in set(local_commands) and not resolve_skill_fn(name):
        return ""
    return "/" + name + (" " + args if args else "")


def build_skill_index(components: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Build multi-valued identity maps across local, project, and plugin skills."""
    comp = components if isinstance(components, dict) else {}
    skills = comp.get("skills") if isinstance(comp.get("skills"), dict) else {}
    plugin_skills_info = comp.get("plugin_skills") if isinstance(comp.get("plugin_skills"), dict) else {}
    commands_info = comp.get("commands") if isinstance(comp.get("commands"), dict) else {}
    plugin_cmds_info = comp.get("plugin_commands") if isinstance(comp.get("plugin_commands"), dict) else {}

    local_dirs: Set[str] = set(skills.get("names") or ())
    alias_to_dirs: Dict[str, Set[str]] = {}
    dir_to_aliases: Dict[str, Set[str]] = {}

    def _add_alias(alias: str, target_dir: str) -> None:
        if not alias or not target_dir:
            return
        alias_to_dirs.setdefault(alias, set()).add(target_dir)
        dir_to_aliases.setdefault(target_dir, set()).add(alias)

    for d in local_dirs:
        _add_alias(d, d)

    for k, v in (skills.get("name_to_dir") or {}).items():
        if isinstance(k, str) and isinstance(v, str):
            _add_alias(k, v)
    for k, vals in (skills.get("alias_to_dirs") or {}).items():
        if isinstance(k, str) and isinstance(vals, (list, set, tuple)):
            for v in vals:
                if isinstance(v, str):
                    _add_alias(k, v)
    for d, fm in (skills.get("dir_to_name") or {}).items():
        if isinstance(d, str) and isinstance(fm, str):
            _add_alias(fm, d)

    plugin_skills: Set[str] = set(plugin_skills_info.get("names") or ())
    plugin_bare_to_qualified: Dict[str, Set[str]] = {}
    for ps in plugin_skills:
        if isinstance(ps, str) and ":" in ps:
            _, bare = ps.split(":", 1)
            plugin_bare_to_qualified.setdefault(bare, set()).add(ps)
    for alias, qnames in (plugin_skills_info.get("alias_to_qualified") or {}).items():
        if isinstance(alias, str) and isinstance(qnames, (list, set, tuple)):
            for qn in qnames:
                if isinstance(qn, str):
                    plugin_bare_to_qualified.setdefault(alias, set()).add(qn)

    plugin_cmds: Set[str] = set(plugin_cmds_info.get("names") or ())
    local_cmds: Set[str] = set(commands_info.get("names") or ())

    # Normalized lookup index for ambiguity-safe matching (case / dash / underscore).
    norm_to_dirs: Dict[str, Set[str]] = {}
    for d in local_dirs:
        norm_to_dirs.setdefault(normalize_ident(d), set()).add(d)
    for alias, dirs in alias_to_dirs.items():
        norm_to_dirs.setdefault(normalize_ident(alias), set()).update(dirs)

    subdir_cmds: Set[str] = {c for c in (local_cmds | plugin_cmds) if "/" in c}

    return {
        "local_dirs": local_dirs,
        "alias_to_dirs": alias_to_dirs,
        "dir_to_aliases": dir_to_aliases,
        "plugin_skills": plugin_skills,
        "plugin_bare_to_qualified": plugin_bare_to_qualified,
        "plugin_cmds": plugin_cmds,
        "local_cmds": local_cmds,
        "norm_to_dirs": norm_to_dirs,
        "subdir_cmds": subdir_cmds,
    }


def inventory_generation(facade: Any) -> str:
    """Stable digest of the current skill/plugin/command inventory for cache keys."""
    try:
        comp = facade._cached_measure_components()
    except Exception:
        return "err"
    comp = comp if isinstance(comp, dict) else {}
    skills = comp.get("skills") if isinstance(comp.get("skills"), dict) else {}
    ps = comp.get("plugin_skills") if isinstance(comp.get("plugin_skills"), dict) else {}
    cmds = comp.get("commands") if isinstance(comp.get("commands"), dict) else {}
    pcmds = comp.get("plugin_commands") if isinstance(comp.get("plugin_commands"), dict) else {}
    alias_map = skills.get("alias_to_dirs") or skills.get("name_to_dir")
    alias_map = alias_map if isinstance(alias_map, dict) else {}
    payload = {
        "s": sorted(set(skills.get("names") or ())),
        "a": {k: sorted(v) if isinstance(v, (list, set, tuple)) else [v]
              for k, v in sorted(alias_map.items())},
        "p": sorted(set(ps.get("names") or ())),
        "c": sorted(set(cmds.get("names") or ())),
        "pc": sorted(set(pcmds.get("names") or ())),
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def resolve_slash_targets(
    cmd_name: str,
    components: Optional[Dict[str, Any]],
    local_builtins: Iterable[str] = DEFAULT_LOCAL_COMMANDS,
    idx: Optional[Dict[str, Any]] = None,
) -> List[str]:
    """Resolve a slash command name to canonical skill identifier(s) to record.

    Preserves plugin-only qualified names (e.g. 'pkg:review') and protects all
    plausible local/project alias matches. Built-in commands that do not match
    any installed skill return []. A caller that asks for many names passes its
    own build_skill_index(components) as `idx`, so it is not built again each time.
    """
    if not cmd_name or not isinstance(cmd_name, str):
        return []
    if mcp_server_from_tool(cmd_name):
        return []  # Handled by MCP prompt tracking, not skill stats.

    if idx is None:
        idx = build_skill_index(components)
    local_dirs = idx["local_dirs"]
    alias_to_dirs = idx["alias_to_dirs"]
    plugin_skills = idx["plugin_skills"]
    plugin_bare = idx["plugin_bare_to_qualified"]

    matches: List[str] = []

    def _add(val: str) -> None:
        if val and val not in matches:
            matches.append(val)

    # Exact plugin-qualified skill (preserve raw qualified identity!).
    if cmd_name in plugin_skills:
        _add(cmd_name)

    # Exact local dir or alias (supports multi-valued global + project aliases!).
    if cmd_name in local_dirs:
        _add(cmd_name)
    for d in sorted(alias_to_dirs.get(cmd_name, ())):
        _add(d)

    # Qualified name 'pkg:child': preserve raw qualified name if plugin exists or
    # matches parent/child; also check child/parent local skills.
    if ":" in cmd_name:
        parent, child = cmd_name.split(":", 1)
        if cmd_name in idx["plugin_cmds"]:
            _add(cmd_name)
        for cand in (child, parent):
            if cand in local_dirs:
                _add(cand)
            for d in sorted(alias_to_dirs.get(cand, ())):
                _add(d)
        if not matches and any(ps.startswith(parent + ":") for ps in plugin_skills):
            _add(cmd_name)
    else:
        # Bare name matching a plugin skill when no local match exists.
        if not matches and cmd_name in plugin_bare:
            for qn in sorted(plugin_bare[cmd_name]):
                _add(qn)

    if matches:
        return matches

    # Built-in commands without a matching installed skill do not count as skills.
    if cmd_name.lower() in set(local_builtins):
        return []
    return []


def expand_used_skills(raw_used: Iterable[str], components: Optional[Dict[str, Any]]) -> Set[str]:
    """Expand observed skill names into every plausible matching installed dir/name.

    Shared across dashboard, savings, prefix_cost, and apply_safe for strict parity.
    Ambiguity protects every plausible match:
      - 'pkg:review' protects 'pkg:review', 'pkg', 'review', and any alias for them.
      - 'review' protects every global/project dir declaring alias 'review'.
      - dash/underscore/case variants protect every matching installed skill.
    """
    idx = build_skill_index(components)
    local_dirs = idx["local_dirs"]
    alias_to_dirs = idx["alias_to_dirs"]
    norm_to_dirs = idx["norm_to_dirs"]
    plugin_bare = idx["plugin_bare_to_qualified"]

    protected: Set[str] = set()
    for raw in raw_used:
        if not isinstance(raw, str) or not raw:
            continue
        protected.add(raw)
        candidates = [raw]
        if ":" in raw:
            parent, child = raw.split(":", 1)
            candidates.extend([parent, child])
        for cand in candidates:
            if not cand:
                continue
            if cand in local_dirs:
                protected.add(cand)
            protected.update(alias_to_dirs.get(cand, ()))
            protected.update(plugin_bare.get(cand, ()))
            norm = normalize_ident(cand)
            if norm and norm in norm_to_dirs:
                protected.update(norm_to_dirs[norm])
    return protected


def _skill_names_from_path_text(text: str, idx: Dict[str, Any]) -> List[str]:
    found: List[str] = []
    if not text or "skill" not in text.lower():
        return found
    for m in _SKILL_PATH_RE.finditer(text):
        cand = m.group(1)
        if cand in idx["local_dirs"] or cand in idx["alias_to_dirs"] or cand in idx["plugin_bare_to_qualified"]:
            if cand not in found:
                found.append(cand)
    return found


def extract_indirect_skills(
    record: Dict[str, Any],
    components: Optional[Dict[str, Any]],
    seen_tool_ids: Optional[Set[str]] = None,
    idx: Optional[Dict[str, Any]] = None,
) -> List[str]:
    """Detect indirect skill usage from a single transcript record.

    Counts:
      - Reading/editing/grepping skills/<name>/SKILL.md or skill scripts/refs
      - Shell/hook execution referencing skills/<name>/...
      - isMeta / system frontmatter load ('Base directory for this skill: ...')
      - tool_result-only launch/load evidence ('Launching skill: <name>', etc.)
    Never counts:
      - skill_listing attachments (inventory listing)
      - pasted prose examples or tool_result echoing <command-name>
    Runs on every line of a transcript: pass the file's `idx` (build_skill_index).
    """
    if not isinstance(record, dict):
        return []
    rec_type = record.get("type")
    attachment = record.get("attachment")
    if isinstance(attachment, dict) and attachment.get("type") == "skill_listing":
        return []

    if idx is None:
        idx = build_skill_index(components)
    found: List[str] = []

    def _add_match(name: str) -> None:
        if not name:
            return
        targets = resolve_slash_targets(name, components, idx=idx) or (
            [name] if name in idx["local_dirs"] or name in idx["plugin_skills"] else []
        )
        for t in targets:
            if t not in found:
                found.append(t)

    # 1. Assistant tool_use: file reads/edits/searches & shell execution
    if rec_type == "assistant":
        msg = record.get("message")
        content = msg.get("content") if isinstance(msg, dict) else record.get("content")
        if isinstance(content, list):
            for block in content:
                if not isinstance(block, dict) or block.get("type") != "tool_use":
                    continue
                tid = block.get("id")
                if seen_tool_ids is not None and isinstance(tid, str) and tid and tid in seen_tool_ids:
                    continue
                tname = str(block.get("name") or "")
                inp = block.get("input") if isinstance(block.get("input"), dict) else {}
                if tname in _READ_FILE_TOOLS:
                    for key in ("file_path", "path", "pattern"):
                        val = inp.get(key)
                        if isinstance(val, str):
                            for hit in _skill_names_from_path_text(val, idx):
                                _add_match(hit)
                elif tname in _SHELL_TOOLS:
                    for key in ("command", "cmd"):
                        val = inp.get(key)
                        if isinstance(val, str):
                            for hit in _skill_names_from_path_text(val, idx):
                                _add_match(hit)

    # 2. User records: isMeta frontmatter load & tool_result-only evidence
    elif rec_type == "user":
        msg = record.get("message")
        content = msg.get("content") if isinstance(msg, dict) else (msg if msg is not None else record.get("content"))
        is_meta = bool(record.get("isMeta"))
        texts_meta: List[str] = []
        texts_result: List[str] = []
        if isinstance(content, str):
            if is_meta:
                texts_meta.append(content)
        elif isinstance(content, list):
            for block in content:
                if isinstance(block, str):
                    if is_meta:
                        texts_meta.append(block)
                elif isinstance(block, dict):
                    btype = block.get("type")
                    if btype == "text" and is_meta and isinstance(block.get("text"), str):
                        texts_meta.append(block["text"])
                    elif btype == "tool_result":
                        rc = block.get("content")
                        if isinstance(rc, str):
                            texts_result.append(rc)
                        elif isinstance(rc, list):
                            for sub in rc:
                                if isinstance(sub, dict) and isinstance(sub.get("text"), str):
                                    texts_result.append(sub["text"])

        for txt in texts_meta:
            for m in _BASE_DIR_SKILL_RE.finditer(txt):
                _add_match(m.group(1))
            for m in _SKILL_XML_TAG_RE.finditer(txt):
                _add_match(m.group(1))
            fm = _FRONTMATTER_NAME_RE.match(txt)
            if fm:
                _add_match(fm.group(1))

        for txt in texts_result:
            for m in _RESULT_LAUNCH_RE.finditer(txt):
                _add_match(m.group(1))
            for m in _BASE_DIR_SKILL_RE.finditer(txt):
                _add_match(m.group(1))
            fm = _FRONTMATTER_NAME_RE.match(txt)
            if fm and ("skill" in txt.lower() or fm.group(1) in idx["local_dirs"] or fm.group(1) in idx["alias_to_dirs"]):
                _add_match(fm.group(1))

    # 3. Hook / attachment execution events referencing skills/<name>/...
    elif rec_type in ("attachment", "system", "progress"):
        att_type = attachment.get("type") if isinstance(attachment, dict) else ""
        if att_type and "hook" in str(att_type).lower():
            blob = json.dumps(attachment, ensure_ascii=False)
            for hit in _skill_names_from_path_text(blob, idx):
                _add_match(hit)
        elif isinstance(record.get("hookName"), str) or isinstance(record.get("command"), str):
            blob = str(record.get("hookName") or "") + " " + str(record.get("command") or "")
            for hit in _skill_names_from_path_text(blob, idx):
                _add_match(hit)

    return found


def extract_mcp_usage_from_record(record: Dict[str, Any]) -> Tuple[Set[str], bool]:
    """Extract MCP server names used in a record (direct, resources, prompts, ToolSearch).

    Returns (servers_used, has_unmatched_search_query).
    """
    servers: Set[str] = set()
    if not isinstance(record, dict):
        return servers, False

    rec_type = record.get("type")
    if rec_type == "user":
        for cmd_name, _ in extract_slash_commands(record):
            srv = mcp_server_from_tool(cmd_name)
            if srv:
                servers.add(srv)
        msg = record.get("message")
        content = msg.get("content") if isinstance(msg, dict) else record.get("content")
        if isinstance(content, list):
            for block in content:
                if not isinstance(block, dict) or block.get("type") != "tool_result":
                    continue
                rc = block.get("content")
                if isinstance(rc, list):
                    for sub in rc:
                        if not isinstance(sub, dict):
                            continue
                        if sub.get("type") == "tool_reference":
                            srv = mcp_server_from_tool(sub.get("tool_name"))
                            if srv:
                                servers.add(srv)
                        elif sub.get("name"):
                            srv = mcp_server_from_tool(sub.get("name"))
                            if srv:
                                servers.add(srv)
        return servers, False

    if rec_type == "assistant":
        msg = record.get("message")
        content = msg.get("content") if isinstance(msg, dict) else record.get("content")
        if isinstance(content, list):
            for block in content:
                if not isinstance(block, dict) or block.get("type") != "tool_use":
                    continue
                tname = str(block.get("name") or "")
                inp = block.get("input") if isinstance(block.get("input"), dict) else {}
                srv = mcp_server_from_tool(tname)
                if srv:
                    servers.add(srv)
                elif tname in _MCP_RESOURCE_TOOLS:
                    s = inp.get("server") or inp.get("server_name")
                    if isinstance(s, str) and s.strip():
                        servers.add(s.strip())
                elif tname in _TOOL_SEARCH_NAMES:
                    q = inp.get("query") or inp.get("pattern") or ""
                    if isinstance(q, str):
                        for m in _MCP_EMBEDDED_RE.finditer(q):
                            servers.add(m.group(1))
    return servers, False


def merge_parsed_usage(target: Dict[str, Any], other: Dict[str, Any]) -> None:
    """Merge skills_used, subagents_used, tool_calls, and daily_metrics from a copy/child.

    Uses union/max semantics on shared keys when tool_use IDs overlap, and adds
    exclusive keys so a skill or tool call exclusive to a sibling copy never vanishes.
    """
    if not isinstance(target, dict) or not isinstance(other, dict):
        return
    for field in ("skills_used", "subagents_used", "tool_calls"):
        dst = target.setdefault(field, {})
        src = other.get(field) or {}
        if not isinstance(src, dict):
            continue
        for key, count in src.items():
            if not count:
                continue
            dst[key] = max(int(dst.get(key) or 0), int(count))

    dst_dm = target.setdefault("daily_metrics", {})
    src_dm = other.get("daily_metrics") or {}
    if isinstance(src_dm, dict):
        for day, values in src_dm.items():
            if not isinstance(values, dict):
                continue
            day_dst = dst_dm.setdefault(
                day,
                {"message_count": 0, "duration_minutes": 0, "skills": {}, "subagents": {}, "tool_calls": {}},
            )
            for name in ("skills", "subagents", "tool_calls"):
                sub_dst = day_dst.setdefault(name, {})
                for key, count in (values.get(name) or {}).items():
                    if count:
                        sub_dst[key] = max(int(sub_dst.get(key) or 0), int(count))


def extract_plugin_evidence_from_transcript(
    filepath: Path,
    name_to_keys: Dict[str, Set[str]],
    install_paths: Optional[Dict[str, str]] = None,
) -> Set[str]:
    """Scan one transcript (and optional .meta.json) for all plugin use signals.

    Detects: plugin MCP tools, qualified Skill calls, slash commands (all formats),
    Agent/Task subagent_type, .meta.json agentType, and reads/execs under installPath.
    """
    evidence: Set[str] = set()
    if not name_to_keys:
        return evidence

    def _credit_plugin_name(plug: str) -> None:
        for key in name_to_keys.get(plug, ()):
            evidence.add(key)

    # Check companion .meta.json for subagent agentType (e.g. "pkg:worker")
    meta_path = Path(filepath).with_suffix(".meta.json")
    if meta_path.is_file():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8", errors="ignore"))
            if isinstance(meta, dict):
                atype = str(meta.get("agentType") or "")
                if ":" in atype:
                    _credit_plugin_name(atype.split(":", 1)[0])
        except (OSError, ValueError):
            pass

    names_sorted = sorted(name_to_keys.keys(), key=len, reverse=True)
    name_alt = "|".join(re.escape(n) for n in names_sorted)
    mcp_re = re.compile(r"mcp__(?:plugin_)?(" + name_alt + r")[_:]\w")
    path_pairs = [
        (os.path.normpath(p), key)
        for key, p in (install_paths or {}).items()
        if isinstance(p, str) and p
    ]

    try:
        with open(filepath, "r", encoding="utf-8", errors="ignore") as handle:
            for line in handle:
                if not line.strip():
                    continue
                for m in mcp_re.finditer(line):
                    _credit_plugin_name(m.group(1))
                for norm_path, pkey in path_pairs:
                    if norm_path in line:
                        evidence.add(pkey)
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(rec, dict):
                    continue
                rec_type = rec.get("type")
                if rec_type == "user":
                    for cmd_name, _ in extract_slash_commands(rec):
                        if ":" in cmd_name:
                            _credit_plugin_name(cmd_name.split(":", 1)[0])
                        srv = mcp_server_from_tool(cmd_name)
                        if srv:
                            for m in mcp_re.finditer("mcp__" + srv + "__x"):
                                _credit_plugin_name(m.group(1))
                elif rec_type == "assistant":
                    msg = rec.get("message")
                    content = msg.get("content") if isinstance(msg, dict) else rec.get("content")
                    if isinstance(content, list):
                        for block in content:
                            if not isinstance(block, dict) or block.get("type") != "tool_use":
                                continue
                            tname = str(block.get("name") or "")
                            inp = block.get("input") if isinstance(block.get("input"), dict) else {}
                            if tname == "Skill":
                                sk = str(inp.get("skill") or "")
                                if ":" in sk:
                                    _credit_plugin_name(sk.split(":", 1)[0])
                            elif tname in ("Agent", "Task"):
                                at = str(inp.get("subagent_type") or "")
                                if ":" in at:
                                    _credit_plugin_name(at.split(":", 1)[0])
                            elif tname in _MCP_RESOURCE_TOOLS:
                                srv = str(inp.get("server") or "")
                                if srv in name_to_keys:
                                    _credit_plugin_name(srv)
    except OSError:
        pass
    return evidence
