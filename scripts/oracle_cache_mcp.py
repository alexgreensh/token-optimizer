#!/usr/bin/env python3
"""Structured MCP divergence 4-class splitter & identical-prefix rewrite forensics.

Used by scripts/oracle_cache_prefix.py. Strictly in-memory, aggregates-only,
closed-set allowlisted strings, Python 3.9+ stdlib only (`python3 -I -S -B`).
Never retains or emits raw server names, tool names, paths, or transcript text.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
import hashlib
import json
import re
from typing import Any, Optional, Sequence

TTL_5M_SECONDS = 300.0
TTL_1H_SECONDS = 3600.0

MCP_DIVERGENCE_CLASSES: tuple[str, ...] = (
    "mcp_same_servers_reordered",
    "mcp_different_server_set",
    "mcp_tool_list_or_desc_drift",
    "mcp_instructions_text_drift",
)

IDENTICAL_REWRITE_SUBCAUSES: tuple[str, ...] = (
    "ttl_mismatch_or_5m_expiry",
    "model_or_variant_diff",
    "beta_headers_diff",
    "tool_choice_diff",
    "uncaptured_cwd_or_branch_diff",
    "uncaptured_prefix_or_provider_eviction",
)

ALLOWED_MCP_REPORT_STRINGS: frozenset[str] = (
    frozenset({
        "mcp_divergence_breakdown",
        "total_mcp_pairs",
        "total_mcp_write_tokens",
        "total_mcp_write_units",
        "total_mcp_pct_of_bill",
        "pct_of_mcp_pairs",
        "reconciliation_ok",
        "same_cwd_pairs",
        "cross_cwd_pairs",
        "late_connect_involved_pairs",
        "sessions_with_late_mcp_connect",
        "sessions_with_init_failed_mcp",
        "identical_prefix_rewrites",
        "total_identical_pairs",
        "pct_of_identical_pairs",
        "total_write_tokens",
        "total_write_units",
        "cold_first_requests_summary",
        "cold_first_requests_no_warm_pred",
        "cold_first_request_write_tokens",
        "cold_first_request_write_units",
        "cold_first_request_write_pct_of_bill",
        "cold_gap_60m_to_115m",
        "cold_gap_115m_to_175m",
        "cold_gap_gt_175m_or_first",
        "cold_gap_60m_to_115m_units",
        "cold_gap_115m_to_175m_units",
        "cold_gap_gt_175m_or_first_units",
    })
    | set(MCP_DIVERGENCE_CLASSES)
    | set(IDENTICAL_REWRITE_SUBCAUSES)
)

_NORM_SRV_RE = re.compile(r"[^A-Za-z0-9_-]")


def _sha16(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:16]


def _normalize_server(name: str) -> str:
    return _NORM_SRV_RE.sub("_", name.strip()).lower()


def _mcp_server_from_tool(tool_name: str) -> Optional[str]:
    if not isinstance(tool_name, str) or not tool_name.startswith("mcp__"):
        return None
    parts = tool_name.split("__", 2)
    return _normalize_server(parts[1]) if len(parts) == 3 and parts[1] else None


def _stable_json(obj: Any) -> str:
    if isinstance(obj, str):
        return obj
    try:
        return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    except (TypeError, ValueError):
        return str(obj)


@dataclass
class McpPrefixSnapshot:
    """Hashed, privacy-safe structural snapshot of MCP tools & instructions at req 0."""
    # Ordered list of (server_hash, tool_hash, content_digest) at req 0
    tool_entries: tuple[tuple[str, str, str], ...] = ()
    # Ordered list of (server_hash, block_digest) for mcp_instructions at req 0
    instr_entries: tuple[tuple[str, str], ...] = ()
    # MCP server hashes present at req 0 (excluding "__builtin__")
    all_mcp_servers: frozenset[str] = field(default_factory=frozenset)
    # MCP server hashes that connected LATE (only appeared after req 0)
    late_added_servers: frozenset[str] = field(default_factory=frozenset)
    # Count of init-reported failed MCP servers (if system/init includes mcp_servers)
    init_failed_mcp_count: int = 0

    def tools_multiset_by_server(self) -> dict[str, Counter]:
        by_srv: dict[str, Counter] = {}
        for srv_h, tool_h, digest in self.tool_entries:
            by_srv.setdefault(srv_h, Counter())[(tool_h, digest)] += 1
        return by_srv

    def instr_by_server(self) -> dict[str, str]:
        out: dict[str, str] = {}
        for srv_h, digest in self.instr_entries:
            out[srv_h] = digest
        return out


@dataclass
class RequestMetaSnapshot:
    """Hashed request-level metadata for identical-prefix rewrite attribution."""
    raw_model_hash: str = ""
    service_tier_hash: str = ""
    speed_hash: str = ""
    thinking_hash: str = ""
    betas_hash: str = ""
    tool_choice_hash: str = ""
    first_ttl_s: float = 0.0
    last_ttl_s: float = 0.0


class McpPrefixTracker:
    """Tracks exact MCP tool/instruction state up to request 0 and late connects after."""

    def __init__(self) -> None:
        # Ordered tool map: tool_hash -> (server_hash, content_digest)
        self._tool_order: list[str] = []
        self._tool_data: dict[str, tuple[str, str]] = {}
        # Ordered instruction map: srv_hash -> block_digest
        self._instr_order: list[str] = []
        self._instr_data: dict[str, str] = {}
        self._late_added_servers: set[str] = set()
        self._init_failed_mcp_count: int = 0
        self._frozen_at_first_req: bool = False
        self._first_req_mcp_servers: frozenset[str] = frozenset()
        # Request metadata observed on session rows up to first request
        self._service_tier_hash: str = ""
        self._speed_hash: str = ""
        self._thinking_hash: str = ""
        self._betas_hash: str = ""
        self._tool_choice_hash: str = ""

    def _add_tool(self, tool_name: str, entry_text: str) -> None:
        tname = tool_name.strip()
        if not tname:
            return
        srv = _mcp_server_from_tool(tname)
        srv_h = _sha16("srv:" + srv) if srv is not None else "__builtin__"
        tool_h = _sha16("tool:" + tname)
        digest = _sha16(entry_text.strip())
        if self._frozen_at_first_req:
            if srv is not None and srv_h not in self._first_req_mcp_servers:
                self._late_added_servers.add(srv_h)
            return
        if tool_h not in self._tool_data:
            self._tool_order.append(tool_h)
        self._tool_data[tool_h] = (srv_h, digest)

    def _remove_tool(self, tool_name: str) -> None:
        if self._frozen_at_first_req:
            return
        tool_h = _sha16("tool:" + tool_name.strip())
        if tool_h in self._tool_data:
            del self._tool_data[tool_h]
            self._tool_order = [h for h in self._tool_order if h != tool_h]

    def _add_instr(self, server_name: str, block_text: str) -> None:
        norm = _normalize_server(server_name)
        if not norm:
            return
        srv_h = _sha16("srv:" + norm)
        digest = _sha16(block_text.strip())
        if self._frozen_at_first_req:
            if srv_h not in self._first_req_mcp_servers:
                self._late_added_servers.add(srv_h)
            return
        if srv_h not in self._instr_data:
            self._instr_order.append(srv_h)
        self._instr_data[srv_h] = digest

    def _remove_instr(self, server_name: str) -> None:
        if self._frozen_at_first_req:
            return
        norm = _normalize_server(server_name)
        if not norm:
            return
        srv_h = _sha16("srv:" + norm)
        if srv_h in self._instr_data:
            del self._instr_data[srv_h]
            self._instr_order = [h for h in self._instr_order if h != srv_h]

    def _capture_req_meta(self, row: dict[str, Any]) -> None:
        if self._frozen_at_first_req:
            return
        msg = row.get("message") if isinstance(row.get("message"), dict) else {}
        req_obj = row.get("request") if isinstance(row.get("request"), dict) else {}
        usage = msg.get("usage") if isinstance(msg.get("usage"), dict) else {}
        headers = row.get("headers") if isinstance(row.get("headers"), dict) else {}
        req_headers = req_obj.get("headers") if isinstance(req_obj.get("headers"), dict) else {}

        for cand in (usage.get("service_tier"), msg.get("service_tier"), row.get("service_tier")):
            if isinstance(cand, str) and cand.strip():
                self._service_tier_hash = _sha16("tier:" + cand.strip().lower())
                break
        for cand in (usage.get("speed"), msg.get("speed"), row.get("speed")):
            if isinstance(cand, str) and cand.strip():
                self._speed_hash = _sha16("speed:" + cand.strip().lower())
                break
        for cand in (
            row.get("thinkingMetadata"), row.get("thinking"),
            msg.get("thinking"), req_obj.get("thinking"), row.get("effort"),
        ):
            if cand is not None and cand != "" and cand != {}:
                self._thinking_hash = _sha16("think:" + _stable_json(cand))
                break
        for cand in (
            row.get("betas"), msg.get("betas"), req_obj.get("betas"),
            row.get("anthropic_beta"), headers.get("anthropic-beta"),
            req_headers.get("anthropic-beta"),
        ):
            if cand is not None and cand != "" and cand != []:
                norm_b = sorted(str(x).strip() for x in cand) if isinstance(cand, list) else str(cand).strip()
                self._betas_hash = _sha16("betas:" + _stable_json(norm_b))
                break
        for cand in (
            row.get("tool_choice"), msg.get("tool_choice"),
            req_obj.get("tool_choice"), row.get("permissionMode"),
        ):
            if cand is not None and cand != "":
                self._tool_choice_hash = _sha16("tc:" + _stable_json(cand))
                break

    def _consume_tools_list(self, tools_obj: Any) -> None:
        if not isinstance(tools_obj, list):
            return
        for item in tools_obj:
            if isinstance(item, str) and item.strip():
                tname = item.split(None, 1)[0].strip()
                self._add_tool(tname, item)
            elif isinstance(item, dict):
                tname = str(item.get("name") or "").strip()
                if tname:
                    self._add_tool(tname, _stable_json(item))

    def on_row(self, row: dict[str, Any]) -> None:
        self._capture_req_meta(row)
        rtype = row.get("type")
        attachment = row.get("attachment") if isinstance(row.get("attachment"), dict) else None
        if rtype == "attachment" and attachment:
            atype = attachment.get("type")
            if atype == "deferred_tools_delta":
                for rem in attachment.get("removedNames") or ():
                    if isinstance(rem, str):
                        self._remove_tool(rem)
                for line in attachment.get("addedLines") or ():
                    if isinstance(line, str) and line.strip():
                        tname = line.split(None, 1)[0].strip()
                        self._add_tool(tname, line)
                for item in attachment.get("surfacedDefinitions") or ():
                    if isinstance(item, dict):
                        defn = item.get("definition")
                        tname = str(item.get("name") or (defn.get("name") if isinstance(defn, dict) else "") or "").strip()
                        if tname:
                            self._add_tool(tname, _stable_json(defn if defn is not None else item))
                    elif isinstance(item, str) and item.strip():
                        tname = item.split(None, 1)[0].strip()
                        self._add_tool(tname, item)
            elif atype == "mcp_instructions_delta":
                for rem in attachment.get("removedNames") or ():
                    if isinstance(rem, str):
                        self._remove_instr(rem)
                names = attachment.get("addedNames") or []
                blocks = attachment.get("addedBlocks") or []
                if isinstance(names, list) and isinstance(blocks, list) and len(names) == len(blocks):
                    for nm, blk in zip(names, blocks):
                        if isinstance(nm, str) and isinstance(blk, str) and blk.strip():
                            self._add_instr(nm, blk)
                elif isinstance(blocks, list):
                    for idx, blk in enumerate(blocks):
                        txt = _stable_json(blk)
                        if txt.strip():
                            self._add_instr(f"__anon_{idx}", txt)

        if rtype == "system" and row.get("subtype") == "init":
            if row.get("tools"):
                self._consume_tools_list(row["tools"])
            if not self._frozen_at_first_req and isinstance(row.get("mcp_servers"), list):
                for entry in row["mcp_servers"]:
                    if isinstance(entry, dict) and str(entry.get("status") or "").lower() in ("failed", "error", "disconnected"):
                        self._init_failed_mcp_count += 1
        elif row.get("tools"):
            self._consume_tools_list(row["tools"])

    def on_first_request(self) -> None:
        if self._frozen_at_first_req:
            return
        self._frozen_at_first_req = True
        srvs = {srv_h for srv_h, _ in self._tool_data.values() if srv_h != "__builtin__"}
        srvs.update(self._instr_data.keys())
        self._first_req_mcp_servers = frozenset(srvs)

    def build_mcp_snapshot(self) -> McpPrefixSnapshot:
        if not self._frozen_at_first_req:
            self.on_first_request()
        tool_entries = tuple(
            (self._tool_data[th][0], th, self._tool_data[th][1])
            for th in self._tool_order
            if th in self._tool_data
        )
        instr_entries = tuple(
            (sh, self._instr_data[sh])
            for sh in self._instr_order
            if sh in self._instr_data
        )
        return McpPrefixSnapshot(
            tool_entries=tool_entries,
            instr_entries=instr_entries,
            all_mcp_servers=self._first_req_mcp_servers,
            late_added_servers=frozenset(self._late_added_servers),
            init_failed_mcp_count=self._init_failed_mcp_count,
        )

    def build_req_meta(
        self,
        raw_model_hash: str,
        first_ttl_s: float,
        last_ttl_s: float,
    ) -> RequestMetaSnapshot:
        return RequestMetaSnapshot(
            raw_model_hash=raw_model_hash,
            service_tier_hash=self._service_tier_hash,
            speed_hash=self._speed_hash,
            thinking_hash=self._thinking_hash,
            betas_hash=self._betas_hash,
            tool_choice_hash=self._tool_choice_hash,
            first_ttl_s=first_ttl_s,
            last_ttl_s=last_ttl_s,
        )


def classify_mcp_divergence(
    cur: McpPrefixSnapshot,
    prev: McpPrefixSnapshot,
) -> tuple[str, bool]:
    """Classify an MCP/tool prefix divergence into 4 strictly disjoint classes.

    Returns (mcp_class, late_connect_involved).
    Precedence:
      1. mcp_different_server_set    (server sets differ -> failed/late/per-project)
      2. mcp_tool_list_or_desc_drift (same server set, tool list or desc/schema differs)
      3. mcp_instructions_text_drift (same server set & tools, instructions text differs)
      4. mcp_same_servers_reordered  (same servers, tools & instructions, order only)
    """
    if cur.all_mcp_servers != prev.all_mcp_servers:
        diff_srvs = cur.all_mcp_servers ^ prev.all_mcp_servers
        late_involved = bool(
            (diff_srvs & cur.late_added_servers) or (diff_srvs & prev.late_added_servers)
        )
        return "mcp_different_server_set", late_involved

    if cur.tools_multiset_by_server() != prev.tools_multiset_by_server():
        return "mcp_tool_list_or_desc_drift", False

    if cur.instr_by_server() != prev.instr_by_server():
        return "mcp_instructions_text_drift", False

    return "mcp_same_servers_reordered", False


def classify_identical_prefix_rewrite(cur: Any, prev: Any) -> str:
    """Classify why a warm pair with byte-identical captured prefix still rewrote."""
    cm = cur.req_meta
    pm = prev.req_meta
    gap_s: Optional[float] = None
    if cur.first_ts is not None and prev.last_ts is not None:
        gap_s = max(0.0, cur.first_ts - prev.last_ts)

    # 1. TTL mismatch or predecessor 5m TTL expired (> 5m) despite <= 1h window.
    if pm.last_ttl_s == TTL_5M_SECONDS and gap_s is not None and gap_s > TTL_5M_SECONDS:
        return "ttl_mismatch_or_5m_expiry"
    if pm.last_ttl_s > 0.0 and cm.first_ttl_s > 0.0 and pm.last_ttl_s != cm.first_ttl_s:
        return "ttl_mismatch_or_5m_expiry"

    # 2. Model or deployment/thinking variant difference.
    if (
        (cm.raw_model_hash and pm.raw_model_hash and cm.raw_model_hash != pm.raw_model_hash)
        or cm.service_tier_hash != pm.service_tier_hash
        or cm.speed_hash != pm.speed_hash
        or cm.thinking_hash != pm.thinking_hash
    ):
        return "model_or_variant_diff"

    # 3. Beta headers or CLI version change.
    if (
        cm.betas_hash != pm.betas_hash
        or (cur.cli_version_hash and prev.cli_version_hash and cur.cli_version_hash != prev.cli_version_hash)
    ):
        return "beta_headers_diff"

    # 4. tool_choice / permissionMode change.
    if cm.tool_choice_hash != pm.tool_choice_hash:
        return "tool_choice_diff"

    # 5. System prompt not logged verbatim, and cwd or git branch differed.
    if "system" not in cur.slots or "system" not in prev.slots:
        if (
            (cur.cwd_hash and prev.cwd_hash and cur.cwd_hash != prev.cwd_hash)
            or (cur.git_branch_hash and prev.git_branch_hash and cur.git_branch_hash != prev.git_branch_hash)
        ):
            return "uncaptured_cwd_or_branch_diff"

    return "uncaptured_prefix_or_provider_eviction"


def summarize_cold_first_requests(
    cold_records: Sequence[tuple[Optional[float], int, float]],
    ref_total: float,
) -> dict[str, Any]:
    """Summarize cold first requests (no warm predecessor <= 1h) by reachability gap."""
    total_n = len(cold_records)
    total_tok = sum(r[1] for r in cold_records)
    total_u = sum(r[2] for r in cold_records)
    g1_n = g2_n = g3_n = 0
    g1_u = g2_u = g3_u = 0.0
    for gap_s, _tok, units in cold_records:
        if gap_s is not None and TTL_1H_SECONDS < gap_s <= 6900.0:
            g1_n += 1
            g1_u += units
        elif gap_s is not None and 6900.0 < gap_s <= 10500.0:
            g2_n += 1
            g2_u += units
        else:
            g3_n += 1
            g3_u += units
    return {
        "cold_first_requests_no_warm_pred": total_n,
        "cold_first_request_write_tokens": total_tok,
        "cold_first_request_write_units": round(total_u, 2),
        "cold_first_request_write_pct_of_bill": round(total_u * 100.0 / ref_total, 4) if ref_total else 0.0,
        "cold_gap_60m_to_115m": g1_n,
        "cold_gap_115m_to_175m": g2_n,
        "cold_gap_gt_175m_or_first": g3_n,
        "cold_gap_60m_to_115m_units": round(g1_u, 2),
        "cold_gap_115m_to_175m_units": round(g2_u, 2),
        "cold_gap_gt_175m_or_first_units": round(g3_u, 2),
    }
