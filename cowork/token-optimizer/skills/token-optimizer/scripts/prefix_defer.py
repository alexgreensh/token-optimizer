"""Opt-in zero-quality-loss MCP deferral recommendations and guarded edits for apply-safe.

Extends Token Optimizer's existing apply-safe preview/token/lock/backup/receipt/undo
flow with two zero-quality-loss prefix-shrinking actions:
  1. defer_mcp:<server>  -- remove `alwaysLoad: true` on a never-used user-level MCP
     server so Claude Code defers full tool schemas via Tool Search (keeping all tools
     100% discoverable and callable on demand).
  2. enable_tool_search  -- remove explicit `env.ENABLE_TOOL_SEARCH = "false"` from
     settings.json when no proxy or env override blocks Tool Search and eager unused
     MCP schemas are observed in transcripts.

Never auto-applies changes, never modifies settings without apply-safe approval, and
lives outside _measure/ mandatory hook sources (0 ms hot-path latency added).
"""
from __future__ import annotations

import os
from typing import Any

from config_mutation import _same, mutate_config
from tool_search_diagnostic import diagnose_tool_search

# Conservative deferred menu-line token estimate per MCP tool (matches oracle_prefix_carry).
DEFERRED_MENU_TOKENS_PER_TOOL = 16


def _norm_alnum(text: str) -> str:
    return "".join(ch.lower() for ch in text if ch.isalnum())


def _tool_search_blocked_by_env(environ: Any, settings_env: dict[str, Any]) -> bool:
    """True if proxy/beta/disable flags block safe Tool Search deferral."""
    for key in ("CLAUDE_CODE_DISABLE_MCP_DEFERRED", "CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS"):
        val = environ.get(key) if key in environ else settings_env.get(key)
        if isinstance(val, str) and val.strip() and val.strip().lower() not in ("0", "false", "no"):
            return True
    return False


def _defer_server_target(facade, name: str, scope: dict[str, Any], data: dict[str, Any],
                         inventory: dict[str, Any], targets) -> dict[str, Any] | None:
    """Validate an alwaysLoad user-level MCP server in settings.json for safe deferral."""
    if (not targets._safe_name(name) or targets._own(facade, name)
            or inventory.get("sources_skipped")):
        return None
    entry = (data.get("mcpServers") or {}).get(name)
    sources = inventory.get("server_sources") or {}
    if (not isinstance(entry, dict) or entry.get("alwaysLoad") is not True
            or entry.get("disabled")
            or sources.get(name) != str(facade.SETTINGS_PATH) + ":mcpServers"
            or (inventory.get("server_scopes") or {}).get(name) != "user"
            or targets.normalize(name) in (inventory.get("ambiguous_servers") or ())
            or sum(targets.normalize(n) == targets.normalize(name) for n in sources) != 1):
        return None
    return dict(
        scope,
        path=scope["settings"],
        sha256=scope["settings_sha256"],
        identity=targets.server_identity(entry),
    )


def _eager_defer_delta(row: dict[str, Any]) -> int:
    """Conservative tokens-per-request saved by deferring an eager MCP server."""
    if not isinstance(row, dict) or row.get("incomplete") or row.get("used"):
        return 0
    if int(row.get("lookup_calls") or 0) > 0:
        return 0
    if row.get("loading") not in ("eager", "mixed"):
        return 0
    prefix_tok = max(0, int(row.get("prefix_tokens") or 0))
    tools = max(1, int(row.get("tools") or 1))
    menu_est = tools * DEFERRED_MENU_TOKENS_PER_TOOL
    return max(0, prefix_tok - menu_est)


def plan_items(
    facade,
    scope: dict[str, Any],
    data: dict[str, Any],
    components: dict[str, Any],
    observations: dict[str, Any],
    tools: set[str],
    tools_known: bool,
    activity: dict[str, Any],
    settings_old: bool,
    targets,
    prefix_cost,
) -> list[dict[str, Any]]:
    """Build advisory apply-safe items for zero-quality-loss MCP deferral."""
    if (not tools_known or not settings_old or observations.get("incomplete")
            or int(activity.get("total_requests") or 0) <= 0):
        return []
    if (observations.get("unmatched_lookups") or {}).get("calls"):
        return []
    schema_costs = observations.get("schema_costs") or {}
    if not isinstance(schema_costs, dict) or not schema_costs:
        return []

    settings_env = data.get("env") if isinstance(data.get("env"), dict) else {}
    if _tool_search_blocked_by_env(os.environ, settings_env):
        return []

    inventory = components.get("mcp_tools") or {}
    items: list[dict[str, Any]] = []

    # 1. enable_tool_search: explicit ENABLE_TOOL_SEARCH="false" in settings.json:env.
    raw_ets = settings_env.get("ENABLE_TOOL_SEARCH")
    env_ets_override = "ENABLE_TOOL_SEARCH" in os.environ and bool(str(os.environ.get("ENABLE_TOOL_SEARCH") or "").strip())
    if isinstance(raw_ets, str) and raw_ets.strip().lower() == "false" and not env_ets_override:
        # Confirm removing ENABLE_TOOL_SEARCH="false" leaves Tool Search healthy (no proxy/beta block).
        hypothetical_env = {k: v for k, v in settings_env.items() if k != "ENABLE_TOOL_SEARCH"}
        hypothetical_settings = dict(data, env=hypothetical_env)
        diag = diagnose_tool_search(os.environ, hypothetical_settings, runtime=scope.get("runtime", "claude"))
        if diag is None or diag[0] == "OK":
            mcp_servers = data.get("mcpServers") if isinstance(data.get("mcpServers"), dict) else {}
            always_load_keys = {
                targets.normalize(n) for n, cfg in mcp_servers.items()
                if isinstance(cfg, dict) and cfg.get("alwaysLoad") is True
            }
            ambiguous = set(inventory.get("ambiguous_servers") or ())
            called_servers = {
                _norm_alnum(t.split("__", 2)[1])
                for t in tools
                if isinstance(t, str) and t.startswith("mcp__") and len(t.split("__", 2)) == 3
            }
            total_saved = 0
            eligible_count = 0
            for srv_key, row in sorted(schema_costs.items()):
                if srv_key in always_load_keys or srv_key in ambiguous:
                    continue
                if _norm_alnum(srv_key) in called_servers:
                    continue
                delta = _eager_defer_delta(row)
                if delta > 0:
                    total_saved += delta
                    eligible_count += 1
            if total_saved > 0 and eligible_count > 0:
                units_per_sess = prefix_cost.expected_units_per_session(facade, activity, total_saved)
                basis = (
                    f"ENABLE_TOOL_SEARCH is false; {eligible_count} unused eager MCP "
                    f"{'server' if eligible_count == 1 else 'servers'} cost ~{total_saved} extra "
                    f"tokens/request vs deferred Tool Search (zero quality loss: tools load on demand)"
                )
                if units_per_sess is not None:
                    basis += f", ~{units_per_sess:.1f} units/session"
                items.append({
                    "id": "enable_tool_search",
                    "kind": "enable_tool_search",
                    "label": "Enable deferred MCP Tool Search (remove ENABLE_TOOL_SEARCH=false)",
                    "tokens_per_request": total_saved,
                    "expected_units_per_session": units_per_sess,
                    "net_usd_month": None,
                    "own_cost_usd_month": 0.0,
                    "current": raw_ets,
                    "target": "default",
                    "target_scope": dict(scope, path=scope["settings"], sha256=scope["settings_sha256"]),
                    "basis": basis,
                    "undo": "measure.py apply-safe --undo <receipt_id>",
                    "default_selected": True,
                })

    # 2. defer_mcp:<server>: remove alwaysLoad: true on never-used user-level MCP servers.
    # Only propose when Tool Search is actually active (or not explicitly disabled).
    diag_now = diagnose_tool_search(os.environ, data, runtime=scope.get("runtime", "claude"))
    if diag_now is None or diag_now[0] == "OK":
        mcp_servers = data.get("mcpServers") if isinstance(data.get("mcpServers"), dict) else {}
        for name in sorted(mcp_servers):
            entry = mcp_servers.get(name)
            if not isinstance(entry, dict) or entry.get("alwaysLoad") is not True:
                continue
            called = any(
                isinstance(t, str) and t.startswith("mcp__")
                and len(t.split("__", 2)) == 3
                and _norm_alnum(t.split("__", 2)[1]) == _norm_alnum(name)
                for t in tools
            )
            if called:
                continue
            row = schema_costs.get(targets.normalize(name))
            saved_tok = _eager_defer_delta(row) if isinstance(row, dict) else 0
            if saved_tok <= 0:
                continue
            target = _defer_server_target(facade, name, scope, data, inventory, targets)
            if not target:
                continue
            units_per_sess = prefix_cost.expected_units_per_session(facade, activity, saved_tok)
            eager_tok = int(row["prefix_tokens"])
            deferred_tok = max(0, eager_tok - saved_tok)
            basis = (
                f"0 uses in 30 days, alwaysLoad=true carries ~{eager_tok} tokens/request "
                f"vs ~{deferred_tok} deferred (saves ~{saved_tok} tokens/request, tools stay callable via ToolSearch)"
            )
            if units_per_sess is not None:
                basis += f", ~{units_per_sess:.1f} units/session"
            items.append({
                "id": "defer_mcp:" + name,
                "kind": "defer_mcp",
                "label": "Defer unused MCP server " + name + " (remove alwaysLoad)",
                "tokens_per_request": saved_tok,
                "expected_units_per_session": units_per_sess,
                "net_usd_month": None,
                "own_cost_usd_month": 0.0,
                "current": True,
                "target": False,
                "eager_tokens": eager_tok,
                "deferred_tokens": deferred_tok,
                "target_scope": target,
                "basis": basis,
                "undo": "measure.py apply-safe --undo <receipt_id>",
                "default_selected": True,
            })

    return items


def apply_defer_mcp(
    facade,
    name: str,
    original: dict[str, Any],
    target: dict[str, Any],
    expected_sha256: str,
    targets,
    *,
    settings_replaced=None,
) -> dict[str, Any]:
    """Remove `alwaysLoad: true` from one approved user-level MCP server in settings.json."""
    scope = targets.context(facade)
    if not target or scope["settings"] != target.get("path"):
        return {"ok": False}
    if any(k in target and target[k] != v for k, v in scope.items()):
        return {"ok": False}
    raw = facade.SETTINGS_PATH.read_bytes()
    data = targets._json(raw)
    if not _same(data, original) or targets.digest(raw) != expected_sha256:
        return {"ok": False}
    entry = (data.get("mcpServers") or {}).get(name)
    if not isinstance(entry, dict) or entry.get("alwaysLoad") is not True:
        return {"ok": False}
    if targets.server_identity(entry) != target.get("identity"):
        return {"ok": False}
    scope["settings_sha256"] = expected_sha256
    if not _defer_server_target(facade, name, scope, data, facade.count_mcp_tools_and_servers(), targets):
        return {"ok": False}

    after_identity: list[str] = []

    def edit(cfg, _text):
        servers = cfg.get("mcpServers")
        if not isinstance(servers, dict) or name not in servers:
            return False
        cur = servers[name]
        if not isinstance(cur, dict) or cur.get("alwaysLoad") is not True:
            return False
        if targets.server_identity(cur) != target["identity"]:
            return False
        del cur["alwaysLoad"]
        after_identity[:] = [targets.server_identity(cur)]
        return True

    ok = mutate_config(
        facade,
        "claude",
        edit,
        expected_path=target["path"],
        expected_sha256=expected_sha256,
        settings_replaced=settings_replaced,
    )
    if not ok:
        return {"ok": False}
    original["mcpServers"][name].pop("alwaysLoad", None)
    return {
        "ok": True,
        "before": True,
        "after": False,
        "after_identity": after_identity[0] if after_identity else "",
    }


def undo_defer_mcp(
    facade,
    name: str,
    original_backup: dict[str, Any],
    item: dict[str, Any],
    expected_settings_path: str,
    targets,
) -> bool:
    """Restore `alwaysLoad: true` on one server, refusing if edited independently."""
    scope, current = targets.snapshot(facade)
    if scope["settings"] != expected_settings_path:
        return False
    old = (original_backup.get("mcpServers") or {}).get(name)
    if not isinstance(old, dict) or old.get("alwaysLoad") is not True:
        return False
    cur = (current.get("mcpServers") or {}).get(name)
    if not isinstance(cur, dict):
        return False
    # Already restored identically -> idempotent success.
    if _same(cur, old):
        return True
    expected_after_id = item.get("after_identity")
    expected_without = {k: v for k, v in old.items() if k != "alwaysLoad"}
    if "alwaysLoad" in cur:
        return False
    if expected_after_id and targets.server_identity(cur) != expected_after_id:
        return False
    if not expected_after_id and not _same(cur, expected_without):
        return False

    def edit(cfg, _text):
        servers = cfg.get("mcpServers")
        if not isinstance(servers, dict) or not isinstance(servers.get(name), dict):
            return False
        entry = servers[name]
        if "alwaysLoad" in entry:
            return False
        if expected_after_id and targets.server_identity(entry) != expected_after_id:
            return False
        entry["alwaysLoad"] = True
        return True

    return bool(
        mutate_config(
            facade,
            "claude",
            edit,
            expected_path=expected_settings_path,
            expected_sha256=scope["settings_sha256"],
        )
    )


def apply_enable_tool_search(
    facade,
    item: dict[str, Any],
    original: dict[str, Any],
    target: dict[str, Any],
    expected_sha256: str,
    targets,
    *,
    settings_replaced=None,
) -> dict[str, Any]:
    """Remove explicit `env.ENABLE_TOOL_SEARCH = 'false'` from settings.json."""
    scope = targets.context(facade)
    if not target or scope["settings"] != target.get("path"):
        return {"ok": False}
    if any(k in target and target[k] != v for k, v in scope.items()):
        return {"ok": False}
    raw = facade.SETTINGS_PATH.read_bytes()
    data = targets._json(raw)
    if not _same(data, original) or targets.digest(raw) != expected_sha256:
        return {"ok": False}
    env = data.get("env")
    expected_before = item.get("current")
    if (not isinstance(env, dict) or not isinstance(expected_before, str)
            or env.get("ENABLE_TOOL_SEARCH") != expected_before
            or expected_before.strip().lower() != "false"):
        return {"ok": False}
    if _tool_search_blocked_by_env(os.environ, env):
        return {"ok": False}
    removed_empty_env = len(env) == 1

    def edit(cfg, _text):
        cfg_env = cfg.get("env")
        if not isinstance(cfg_env, dict) or cfg_env.get("ENABLE_TOOL_SEARCH") != expected_before:
            return False
        del cfg_env["ENABLE_TOOL_SEARCH"]
        if not cfg_env:
            del cfg["env"]
        return True

    ok = mutate_config(
        facade,
        "claude",
        edit,
        expected_path=target["path"],
        expected_sha256=expected_sha256,
        allow_removing_keys=("env", "env.ENABLE_TOOL_SEARCH") if removed_empty_env else ("env.ENABLE_TOOL_SEARCH",),
        settings_replaced=settings_replaced,
    )
    if not ok:
        return {"ok": False}
    orig_env = original.get("env")
    if isinstance(orig_env, dict):
        orig_env.pop("ENABLE_TOOL_SEARCH", None)
        if not orig_env:
            original.pop("env", None)
    return {
        "ok": True,
        "before": expected_before,
        "after": "default",
        "removed_empty_env": removed_empty_env,
    }


def undo_enable_tool_search(
    facade,
    original_backup: dict[str, Any],
    item: dict[str, Any],
    expected_settings_path: str,
    targets,
) -> bool:
    """Restore original `env.ENABLE_TOOL_SEARCH`, refusing to overwrite a later user edit."""
    scope, current = targets.snapshot(facade)
    if scope["settings"] != expected_settings_path:
        return False
    orig_env = original_backup.get("env")
    before = item.get("before")
    if not isinstance(orig_env, dict) or not isinstance(before, str) or orig_env.get("ENABLE_TOOL_SEARCH") != before:
        return False
    cur_env = current.get("env")
    if cur_env is not None and not isinstance(cur_env, dict):
        return False
    if isinstance(cur_env, dict) and "ENABLE_TOOL_SEARCH" in cur_env:
        return cur_env.get("ENABLE_TOOL_SEARCH") == before

    def edit(cfg, _text):
        c_env = cfg.get("env")
        if c_env is None:
            c_env = {}
            cfg["env"] = c_env
        if not isinstance(c_env, dict) or "ENABLE_TOOL_SEARCH" in c_env:
            return False
        c_env["ENABLE_TOOL_SEARCH"] = before
        return True

    return bool(
        mutate_config(
            facade,
            "claude",
            edit,
            expected_path=expected_settings_path,
            expected_sha256=scope["settings_sha256"],
        )
    )
