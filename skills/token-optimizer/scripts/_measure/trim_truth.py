"""Is a booked setup saving ours, and does it still hold?

The setup ledger books what Token Optimizer removed. This module answers the
questions a ledger row cannot answer about itself:

  audit_copy      does an audit backup show the text as it was right before the
                  file was changed? A file with the same name is not proof.
  booked_tokens   did an approved change already book this shrink?
  settle          has the person put back what we removed, or deleted the file? Then close the row.
  runs_below      did sessions of this project run inside the folder we changed?
  servers_seen    which MCP servers did this session really load?
  listed_tokens   what did a skill cost in the listing? Hidden ones cost nothing.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

RECEIPTS_FILE = "apply_safe_receipts.jsonl"
COPY_WINDOW_S = 86400.0   # an audit copies a file, then changes it in the same sitting
OLD_ROW_WINDOW_S = 7 * 86400.0   # a recorded shrink can be seen some days after the audit
_MCP_TOOL_RE = re.compile(r"mcp__(.+?)__")


def _norm(name):
    return re.sub(r"[^A-Za-z0-9_-]", "_", str(name or "").strip()).lower()


def _json_object(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _dict(value):
    return value if isinstance(value, dict) else {}


# ------------------------------------------------------------------ evidence

def _audit_copies(root, live_dir, component, item, scope):
    """(copy in the backup folder, live file) pairs that are the same file."""
    if component == "claude_md_global":
        return [(root / "CLAUDE.md", live_dir / "CLAUDE.md")]
    if component == "memory_md" and scope.startswith("project:"):
        proj = scope[len("project:"):]
        live = live_dir / "projects" / proj / "memory" / "MEMORY.md"
        return [(root / "projects" / proj / "memory" / "MEMORY.md", live),
                (root / ("MEMORY-" + proj + ".md"), live)]
    if component == "commands":
        return [(root / "commands" / (item + ".md"), live_dir / "commands" / (item + ".md"))]
    if component == "skills":
        live = live_dir / "skills" / item / "SKILL.md"
        return [(root / "skill-descriptions" / (item + ".SKILL.md"), live), (root / (item + ".SKILL.md"), live)]
    return []


def _tokens(path, component):
    from . import _compat
    f = _compat.facade()
    if component in ("skills", "commands"):
        return int(f.estimate_tokens_from_frontmatter(path))
    if component == "memory_md":
        from .structural_seed import loaded_memory_chars
        return int(loaded_memory_chars(path) / f.CHARS_PER_TOKEN)
    return int(f.estimate_tokens_from_file(path))


def audit_copy(folder, claude_dir, component, item, scope, before):
    """The audit's own copy of this file, or "". An audit copies files even when it changes
    nothing, so the copy must hold the text that shrank and the change must follow it."""
    root, live_dir = Path(folder), Path(claude_dir)
    try:
        copied_at = root.stat().st_mtime
    except OSError:
        return ""
    for copy, live in _audit_copies(root, live_dir, component, item, scope):
        if copy.is_symlink() or not copy.is_file():
            continue
        try:
            changed = (live if live.exists() else live.parent).stat().st_mtime
        except OSError:
            continue
        if not copied_at - 2 <= changed <= copied_at + COPY_WINDOW_S:
            continue
        if abs(_tokens(copy, component) - int(before)) <= max(10, int(before) // 10):
            return str(copy)
    return ""


# ------------------------------------------------------------------ receipts

def _dedupes(data_dir):
    """{trim id: approved dedupe target} from apply-safe's receipts."""
    from . import structural_ledger as ledger
    out = {}
    for row in ledger._read_jsonl(os.path.join(str(data_dir), RECEIPTS_FILE)):
        if not isinstance(row, dict):
            continue
        for item in [row.get("item")] + list(row.get("items") or ()):
            if isinstance(item, dict) and item.get("kind") == "dedupe_instructions" and item.get("trim_id"):
                target = _dict(item.get("target_scope"))
                if target.get("path"):
                    out[item["trim_id"]] = target
    return out


def _is_file_of(path, claude_dir, component, item, scope):
    """Is `path` the instruction file this snapshot entry stands for?"""
    from . import structural_ledger as ledger
    p, live_dir = Path(path), Path(claude_dir)
    real, real_dir = Path(os.path.realpath(p)), Path(os.path.realpath(live_dir))
    if component == "claude_md_global":
        return real == real_dir / "CLAUDE.md"
    if component == "rules":
        return any(real == Path(os.path.realpath(base / item))
                   for base in (live_dir / "rules", _rules_root(p)) if base is not None)
    if not component.startswith("claude_md_") or not scope.startswith("tree:") or p.name != item:
        return False
    folders = set()
    for d in (p.parent, real.parent):
        folders |= {d, d.parent} if d.name == ".claude" else {d}
    return scope[len("tree:"):] in {ledger.encode_project(d) for d in folders}


def _rules_root(path):
    return next((d for d in path.parents if d.name == "rules"), None)


def booked_tokens(data_dir, claude_dir, component, item, scope, since):
    """Tokens an approved dedupe already booked for this file since the last snapshot."""
    from . import structural_ledger as ledger
    targets = _dedupes(data_dir)
    if not targets:
        return 0
    return sum(t["tokens"] for t in ledger.load_trims(data_dir)
               if t["id"] in targets and (since is None or t["ts_epoch"] >= since)
               and _is_file_of(targets[t["id"]]["path"], claude_dir, component, item, scope))


# ------------------------------------------------------------------ put back by hand

def _text_is_back(target):
    import instruction_audit as ia
    removed = set(target.get("paragraph_hashes") or ())
    loaded = ia.read_text_and_bytes(Path(target["path"])) if removed else None
    return loaded is not None and any(
        b["hash"] in removed for b in ia.split_markdown_blocks(loaded[1]) if not b["blank"])


def _server_sources(facade, scope):
    """Every {name: server} map a session in this project loads, minus switched-off ones."""
    from . import structural_ledger as ledger
    state = _json_object(Path(facade.HOME) / ".claude.json")
    maps = [_dict(_json_object(facade.SETTINGS_PATH).get("mcpServers")), _dict(state.get("mcpServers"))]
    off = set()
    for path, entry in _dict(state.get("projects")).items():
        if "project:" + ledger.encode_project(path) != scope:
            continue
        entry = _dict(entry)
        maps += [_dict(entry.get("mcpServers")), _dict(_json_object(Path(path) / ".mcp.json").get("mcpServers"))]
        off |= {_norm(n) for key in ("disabledMcpServers", "disabledMcpjsonServers")
                for n in (entry.get(key) or ()) if isinstance(n, str)}
    return [{_norm(n): v for n, v in m.items()
             if isinstance(v, dict) and not v.get("disabled") and _norm(n) not in off} for m in maps]


def _server_change_undone(facade, trim):
    settings = _json_object(facade.SETTINGS_PATH)
    if trim["item"] == "enable_tool_search":
        return str(_dict(settings.get("env")).get("ENABLE_TOOL_SEARCH") or "").strip().lower() == "false"
    name = _norm(trim["item"])
    if trim["scope"].startswith("project:"):      # switched off for being unused
        return any(name in m for m in _server_sources(facade, trim["scope"]))
    entry = {_norm(n): v for n, v in _dict(settings.get("mcpServers")).items()}.get(name)
    return _dict(entry).get("alwaysLoad") is True  # deferred, then loaded up front again


_FOLDERS = {}     # (home, project key) -> real folders


def _first_cwd(transcript):
    try:
        with open(transcript, encoding="utf-8", errors="replace") as stream:
            for _, line in zip(range(40), stream):
                if '"cwd"' in line:
                    try:
                        cwd = json.loads(line).get("cwd")
                    except (ValueError, AttributeError):
                        continue
                    if isinstance(cwd, str) and cwd:
                        return cwd
    except OSError:
        pass
    return None


def project_folders(project, home):
    """The real folders behind a project key. "/shop/x" and "/shop-x" share the key "-shop-x"."""
    from . import _compat, structural_ledger as ledger
    if (home, project) not in _FOLDERS:
        listed = _dict(_json_object(Path(home) / ".claude.json").get("projects"))
        found = {p for p in listed if ledger.encode_project(p) == project}
        if not found:
            folder = Path(_compat.facade().CLAUDE_DIR) / "projects" / project
            cwds = (_first_cwd(p) for p in sorted(folder.glob("*.jsonl"))[:20])
            found = {c for c in cwds if c and ledger.encode_project(c) == project}
        _FOLDERS[(home, project)] = frozenset(found)
    return _FOLDERS[(home, project)]


def runs_below(key, project, home):
    """Is every folder this project key can stand for inside the folder `key` names? None when unknown."""
    from . import structural_ledger as ledger
    folders = project_folders(project, str(home))
    return None if not folders else all(
        key in {ledger.encode_project(d) for path in (Path(f), Path(os.path.realpath(f))) for d in (path, *path.parents)}
        for f in folders)


def _changed_at(path, trim):
    """Latest moment this change can have happened: the file was last written then."""
    from . import structural_ledger as ledger
    now = ledger.to_epoch(ledger.now_iso())
    try:
        written = Path(path).stat().st_mtime
    except OSError:
        return now
    return written if trim["ts_epoch"] <= written <= now else now


def _gone_since(facade, trim):
    """When the file a trim shortened stopped loading at all (removed, or memory switched off), or None."""
    from . import structural_ledger as ledger
    if int(trim["tokens_after"]) <= 0:
        return None      # we removed it ourselves
    live_dir = Path(facade.CLAUDE_DIR)
    if trim["component"] == "claude_md_global":
        live = live_dir / "CLAUDE.md"
    elif trim["component"] == "memory_md" and trim["scope"].startswith("project:"):
        live = live_dir / "projects" / trim["scope"][len("project:"):] / "memory" / "MEMORY.md"
        if _json_object(facade.SETTINGS_PATH).get("autoMemoryEnabled") is False:
            off = _changed_at(facade.SETTINGS_PATH, trim)
            return off if live.exists() or not live.parent.is_dir() else min(off, _changed_at(live.parent, trim))
    else:
        return None
    if live.exists() or not live_dir.is_dir():
        return None
    # Removing a file dates its folder, so that is the latest it can have happened.
    folder = next(d for d in live.parents if d.is_dir())
    return min(max(folder.stat().st_mtime, trim["ts_epoch"]), ledger.to_epoch(ledger.now_iso()))


def _unproven_copy(facade, trim):
    """An older version took any same-named audit copy as proof. Is this row one of those?"""
    folder = next((d for d in Path(trim["evidence"]).parents if d.name.startswith("token-optimizer-")), None)
    copy = Path(trim["evidence"])
    if trim["origin"] != "snapshot_diff" or folder is None or not copy.is_file():
        return False
    before = int(trim["tokens_before"])
    return (folder.stat().st_mtime < trim["ts_epoch"] - OLD_ROW_WINDOW_S
            or abs(_tokens(copy, trim["component"]) - before) > max(10, before // 10))


def settle(facade, data_dir=None):
    """Close every row that no longer holds, or never did. Returns the closed ids."""
    from . import structural_ledger as ledger
    data_dir = facade.SNAPSHOT_DIR if data_dir is None else data_dir
    open_trims = [t for t in ledger.load_trims(data_dir) if not t["closed_at"] and not t["reopened"]]
    if not open_trims:
        return []
    targets, closed = _dedupes(data_dir), []
    for trim in open_trims:
        if trim["source"] == "audit_action":
            if _unproven_copy(facade, trim):
                ledger.close_trim(data_dir, trim["id"], trim["ts"], "backup does not prove it")
                closed.append(trim["id"])
                continue
            gone = _gone_since(facade, trim)
            if gone is not None:
                ledger.close_trim(data_dir, trim["id"], _iso(gone), "file no longer loads")
                closed.append(trim["id"])
            continue
        if trim["source"] != "apply_safe":
            continue
        if trim["component"] == "claude_md_dedupe":
            target = Path(targets[trim["id"]]["path"]) if trim["id"] in targets else None
            if target is not None and not os.path.lexists(target) and target.parent.is_dir():
                # The person deleted the whole file. Its folder was last changed then, or later.
                ledger.close_trim(data_dir, trim["id"], _iso(_changed_at(target.parent, trim)), "file no longer loads")
                closed.append(trim["id"])
                continue
            back = target is not None and _text_is_back(targets[trim["id"]])
            where = targets[trim["id"]]["path"] if back else None
        else:
            back = trim["component"] == "mcp_tools" and _server_change_undone(facade, trim)
            where = None if trim["scope"].startswith("project:") else facade.SETTINGS_PATH
        if back:
            when = _iso(_changed_at(where, trim)) if where else ledger.now_iso()
            ledger.close_trim(data_dir, trim["id"], when, "put back by hand")
            closed.append(trim["id"])
    return closed


# ------------------------------------------------------------------ what a session loaded

def servers_seen(records, turns):
    """{normalised server: latest epoch its tools were announced or used} in one transcript."""
    from . import structural_ledger as ledger
    seen = {}

    def note(names, ts):
        epoch = ledger.to_epoch(ts)
        for name in names if epoch is not None else ():
            m = _MCP_TOOL_RE.match(name) if isinstance(name, str) else None
            if m:
                key = _norm(m.group(1))
                seen[key] = max(epoch, seen.get(key, epoch))

    for r in records:
        att = _dict(r.get("attachment")) if isinstance(r, dict) else {}
        if att.get("type") == "deferred_tools_delta":
            note(att.get("addedNames") or (), r.get("timestamp"))
    for t in turns:
        note(t.get("tools_used") or (), t.get("timestamp"))
    return seen


def trims_that_hold(facade, trims, seen, project, session_start):
    """Drop, and close, "server switched off" rows for servers this session loaded anyway."""
    from . import structural_ledger as ledger, structural_value
    keep = []
    for t in trims:
        at = seen.get(_norm(t["item"])) if t["component"] == "mcp_tools" and t["scope"].startswith("project:") else None
        if (at is None or at <= t["ts_epoch"] or session_start is None or session_start < t["ts_epoch"]
                or not structural_value.scope_matches(t["scope"], project, str(facade.HOME))):
            keep.append(t)
        elif not t["closed_at"] or t["closed_epoch"] > session_start:
            ledger.close_trim(facade.SNAPSHOT_DIR, t["id"], _iso(session_start), "server loaded again")
    return keep


def _iso(epoch):
    from datetime import datetime, timezone
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat()


# ------------------------------------------------------------------ skills

def is_hidden(skill_md):
    """True when the model never sees this skill (disable-model-invocation: true)."""
    import instruction_audit as ia
    loaded = ia.read_text_and_bytes(Path(skill_md))
    return loaded is not None and ia.has_disable_model_invocation(loaded[1])


def listed_tokens(facade, name, skill_md):
    """Tokens this skill cost in the listing before it was archived."""
    if is_hidden(skill_md):
        return 0
    mode = _dict(_json_object(facade.SETTINGS_PATH).get("skillOverrides")).get(name)
    if mode in ("off", "user-invocable-only"):
        return 0
    if mode == "name-only":
        return int((len(str(name)) + 3) / facade.CHARS_PER_TOKEN)
    return int(facade.estimate_tokens_from_frontmatter(skill_md))
