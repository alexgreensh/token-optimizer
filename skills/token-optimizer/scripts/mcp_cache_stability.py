#!/usr/bin/env python3
"""Per-user MCP cache-stability analyzer, apply-safe lever, base-prefix keep-warm
evaluator, and measured/estimated savings event booker.

Runs strictly OFF hook hot paths (explicit CLI `measure.py mcp-stability`,
`apply-safe`, advisory audits, and dashboard refresh -> 0 ms added hook latency).
Python 3.9+ stdlib only.

Explicit State Machines:
  1. Per-server stability state:
       STABLE             -> consistent across warm pairs, no late connects or drift.
       FLAPPING_SET       -> present in some warm-pair sessions, absent in others.
       LATE_CONNECT       -> absent on req 0, connects mid-session after req 0.
       TOOL_DRIFT         -> same server set, tool list or description/schema changed.
       INSTRUCTIONS_DRIFT -> same server set & tools, instructions text changed.
       REORDERED_ONLY     -> same set/tools/instructions, only order changed (host-owned).
  2. Durable cache state (`mcp_stability_state.json`, single-writer atomic replace):
       EMPTY -> READY (monotonic `generation` integer; never rolls backwards;
       corrupt or symlinked files fail closed to canonical uncached scan).
  3. Base-prefix keep-warm decision state machine (fail-closed):
       OFF | TRIPPED | COLD_START | PREFIX_UNSTABLE | CALIBRATED_ABSTAIN | ELIGIBLE_PING
  4. Savings booking trust tiers (strictly disjoint):
       mcp_cache_reuse_measured -> MEASURED: requires complete, non-undone
           `stabilize_mcp` apply-safe receipt AND directly observed post-apply
           API `cache_read_input_tokens > 0` on a warm same-model pair.
       cache_prefix_stabilized  -> ESTIMATED: counterfactual avoided rewrites;
           never summed into measured runtime compression totals.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import tempfile
from typing import Any, Callable, Mapping, Optional, Sequence

import price_ratios

TTL_5M_SECONDS, TTL_1H_SECONDS = 300.0, 3600.0

BASE_PREFIX_MIN_TOKENS = 10_000
KEEPWARM_MARGIN, KEEPWARM_LCB_MARGIN = 3.0, 1.25
KEEPWARM_MIN_AT_RISK, KEEPWARM_PRIOR_NO_RETURN = 20, 10
KEEPWARM_PING_FRESH, KEEPWARM_PING_OUTPUT_EST = 1000, 64
KEEPWARM_REWRITE_SHARE, KEEPWARM_TRIPWIRE_MIN_PINGS = 0.73, 5
WILSON_Z_95 = 1.6448536269514722

MCP_MEASURED_EVENT_TYPE = "mcp_cache_reuse_measured"
CACHE_ESTIMATED_EVENT_TYPE = "cache_prefix_stabilized"
STATE_FILENAME = "mcp_stability_state.json"
MAX_FILE_BYTES, MAX_FILES_DEFAULT = 25_000_000, 200

MCP_CLASSES: tuple[str, ...] = (
    "mcp_same_servers_reordered", "mcp_different_server_set",
    "mcp_tool_list_or_desc_drift", "mcp_instructions_text_drift",
)
IDENTICAL_SUBCAUSES: tuple[str, ...] = (
    "ttl_mismatch_or_5m_expiry", "model_or_variant_diff", "beta_headers_diff",
    "tool_choice_diff", "uncaptured_cwd_or_branch_diff", "uncaptured_prefix_or_provider_eviction",
)
SERVER_STATES = frozenset({
    "STABLE", "FLAPPING_SET", "LATE_CONNECT", "TOOL_DRIFT", "INSTRUCTIONS_DRIFT", "REORDERED_ONLY",
})
BASE_KEEPWARM_STATES = frozenset({
    "OFF", "TRIPPED", "COLD_START", "PREFIX_UNSTABLE", "CALIBRATED_ABSTAIN", "ELIGIBLE_PING",
})
_NORM_SRV_RE = re.compile(r"[^A-Za-z0-9_-]")


def _sha16(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:16]


def _norm_server(name: str) -> str:
    return _NORM_SRV_RE.sub("_", name.strip()).lower()


def _norm_alnum(text: str) -> str:
    return "".join(ch.lower() for ch in text if ch.isalnum())


def _mcp_server(tool_name: str) -> Optional[str]:
    if not isinstance(tool_name, str) or not tool_name.startswith("mcp__"):
        return None
    parts = tool_name.split("__", 2)
    return _norm_server(parts[1]) if len(parts) == 3 and parts[1] else None


def _parse_ts(raw: Any) -> Optional[float]:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool) and math.isfinite(raw):
        return float(raw)
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        return datetime.fromisoformat(raw.strip().replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _stable_json(obj: Any) -> str:
    if isinstance(obj, str):
        return obj
    try:
        return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    except (TypeError, ValueError):
        return str(obj)


def _fsync_dir(directory: Path) -> None:
    try:
        fd = os.open(str(directory), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def atomic_write_json(path: Path, payload: Mapping[str, Any]) -> bool:
    """Crash-consistent JSON write: mkstemp -> flush -> fsync -> replace -> fsync dir."""
    if path.is_symlink():
        return False
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix="." + path.name + "-", dir=str(path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, sort_keys=True, allow_nan=False)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
            _fsync_dir(path.parent)
            return True
        finally:
            Path(tmp).unlink(missing_ok=True)
    except (OSError, ValueError, TypeError):
        return False


def _default_price_usd(model: str, tokens: int, w1h: int, w5m: int) -> float:
    if tokens <= 0:
        return 0.0
    card = price_ratios.card(model, tokens) or price_ratios.card("sonnet") or {}
    return tokens * _rewrite_units(model, w1h, w5m) * float(card.get("input") or 0.0) / 1_000_000.0


def _rewrite_units(model: Any, w1h: int, w5m: int) -> float:
    """What writing one token again costs over reading it, in the model's own input tokens."""
    price, total = price_ratios.ratios(model), w1h + w5m
    write = (w1h * price.write_1h + w5m * price.write_5m) / float(total) if total > 0 else price.write_1h
    return max(0.0, write - price.read)


def _facade_price_fn(facade) -> Callable[[str, int, int, int], float]:
    def _price(model: str, tokens: int, w1h: int, w5m: int) -> float:
        if tokens <= 0:
            return 0.0
        try:
            read = float(facade._get_model_cost(model, 0, 0, tokens, 0, per_request=True))
            tot = w1h + w5m
            c1 = int(round(tokens * (w1h / float(tot)))) if tot > 0 else tokens
            write = float(facade._get_model_cost(
                model, 0, 0, 0, tokens, cache_create_1h=c1, cache_create_5m=tokens - c1, per_request=True,
            ))
            if math.isfinite(write) and math.isfinite(read) and write > read:
                return write - read
        except Exception:
            pass
        return _default_price_usd(model, tokens, w1h, w5m)
    return _price


def _first_nonempty(cands: Sequence[Any]) -> Any:
    return next((c for c in cands if c is not None and c != "" and c != [] and c != {}), None)


def _capture_req_meta(row: dict[str, Any], meta: dict[str, str]) -> None:
    msg = row.get("message") if isinstance(row.get("message"), dict) else {}
    req_obj = row.get("request") if isinstance(row.get("request"), dict) else {}
    usage = msg.get("usage") if isinstance(msg.get("usage"), dict) else {}
    hdrs = row.get("headers") if isinstance(row.get("headers"), dict) else {}
    rhdrs = req_obj.get("headers") if isinstance(req_obj.get("headers"), dict) else {}

    tier = _first_nonempty((usage.get("service_tier"), msg.get("service_tier"), row.get("service_tier")))
    if isinstance(tier, str) and tier.strip():
        meta["service_tier"] = tier.strip().lower()
    spd = _first_nonempty((usage.get("speed"), msg.get("speed"), row.get("speed")))
    if isinstance(spd, str) and spd.strip():
        meta["speed"] = spd.strip().lower()
    thk = _first_nonempty((row.get("thinkingMetadata"), row.get("thinking"), msg.get("thinking"), req_obj.get("thinking"), row.get("effort")))
    if thk is not None:
        meta["thinking"] = _sha16(_stable_json(thk))
    betas = _first_nonempty((row.get("betas"), msg.get("betas"), req_obj.get("betas"), row.get("anthropic_beta"), hdrs.get("anthropic-beta"), rhdrs.get("anthropic-beta")))
    if betas is not None:
        val = sorted(str(x).strip() for x in betas) if isinstance(betas, list) else str(betas).strip()
        meta["betas"] = _sha16(_stable_json(val))
    tc = _first_nonempty((row.get("tool_choice"), msg.get("tool_choice"), req_obj.get("tool_choice"), row.get("permissionMode")))
    if tc is not None:
        meta["tool_choice"] = _sha16(_stable_json(tc))


def _extract_session_snapshot(path: Path) -> Optional[dict[str, Any]]:
    """Parse one Claude transcript safely into a compact, non-sensitive summary dict."""
    try:
        if not path.is_file() or path.is_symlink():
            return None
        st = path.stat()
        if st.st_size <= 0 or st.st_size > MAX_FILE_BYTES:
            return None
    except OSError:
        return None

    is_sub = path.parent.name == "subagents" or path.stem.startswith("agent-")
    cwd = git_branch = cli_version = ""
    seen_first = has_sys = False
    first_req: Optional[dict[str, Any]] = None
    last_ts = prev_ts = None
    last_ttl = 0.0
    prev_ttl = TTL_1H_SECONDS
    prev_cached, prev_model = 0, ""

    tool_order: list[str] = []
    tool_data: dict[str, tuple[str, str]] = {}
    instr_order: list[str] = []
    instr_data: dict[str, str] = {}
    other_slots: dict[str, list[str]] = defaultdict(list)
    first_srvs: set[str] = set()
    late_srvs: set[str] = set()
    pending_late: set[str] = set()
    late_breaks: dict[str, list[tuple[int, float]]] = defaultdict(list)
    called_srvs: set[str] = set()
    failed_srvs: set[str] = set()
    req_meta = {"service_tier": "", "speed": "", "thinking": "", "betas": "", "tool_choice": ""}
    seen_ids: set[str] = set()

    def _add_tool(tname: str, text: str) -> None:
        clean = tname.strip()
        if not clean:
            return
        srv = _mcp_server(clean)
        if seen_first:
            if srv and srv not in first_srvs:
                late_srvs.add(srv)
                pending_late.add(srv)
            return
        if clean not in tool_data:
            tool_order.append(clean)
        tool_data[clean] = (srv or "__builtin__", _sha16(text.strip()))

    def _add_instr(sname: str, text: str) -> None:
        norm = _norm_server(sname)
        if not norm:
            return
        if seen_first:
            if norm not in first_srvs:
                late_srvs.add(norm)
                pending_late.add(norm)
            return
        if norm not in instr_data:
            instr_order.append(norm)
        instr_data[norm] = _sha16(text.strip())

    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for raw in fh:
                if not raw.strip():
                    continue
                try:
                    row = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(row, dict):
                    continue
                if row.get("isSidechain") is True or row.get("is_sidechain") is True or row.get("agentId"):
                    is_sub = True
                if not cwd and isinstance(row.get("cwd"), str) and row["cwd"].strip():
                    cwd = row["cwd"].strip()
                if not git_branch and isinstance(row.get("gitBranch"), str) and row["gitBranch"].strip():
                    git_branch = row["gitBranch"].strip()
                if not cli_version and isinstance(row.get("version"), str) and row["version"].strip():
                    cli_version = row["version"].strip()
                ts = _parse_ts(row.get("timestamp") or row.get("ts") or row.get("created_at"))
                if ts is not None:
                    last_ts = ts
                if not seen_first:
                    _capture_req_meta(row, req_meta)

                rtype = row.get("type")
                att = row.get("attachment") if isinstance(row.get("attachment"), dict) else None
                if rtype == "attachment" and att:
                    atype = att.get("type")
                    if atype == "deferred_tools_delta":
                        for rem in (att.get("removedNames") or ()) if not seen_first else ():
                            if isinstance(rem, str) and rem.strip() in tool_data:
                                del tool_data[rem.strip()]
                                tool_order[:] = [t for t in tool_order if t != rem.strip()]
                        for line in att.get("addedLines") or ():
                            if isinstance(line, str) and line.strip():
                                _add_tool(line.split(None, 1)[0], line)
                        for item in att.get("surfacedDefinitions") or ():
                            if isinstance(item, dict):
                                defn = item.get("definition")
                                tn = str(item.get("name") or (defn.get("name") if isinstance(defn, dict) else "") or "")
                                if tn:
                                    _add_tool(tn, _stable_json(defn if defn is not None else item))
                            elif isinstance(item, str) and item.strip():
                                _add_tool(item.split(None, 1)[0], item)
                    elif atype == "mcp_instructions_delta":
                        for rem in (att.get("removedNames") or ()) if not seen_first else ():
                            norm = _norm_server(rem) if isinstance(rem, str) else ""
                            if norm in instr_data:
                                del instr_data[norm]
                                instr_order[:] = [s for s in instr_order if s != norm]
                        names, blocks = att.get("addedNames") or [], att.get("addedBlocks") or []
                        if isinstance(names, list) and isinstance(blocks, list) and len(names) == len(blocks):
                            for nm, blk in zip(names, blocks):
                                if isinstance(nm, str) and isinstance(blk, str) and blk.strip():
                                    _add_instr(nm, blk)
                    elif not seen_first and atype in ("skill_listing", "agent_listing_delta", "instructions", "hook_additional_context"):
                        other_slots[str(atype)].append(_sha16(_stable_json(att)))

                if rtype == "system" and row.get("subtype") == "init":
                    if row.get("system") or row.get("system_prompt"):
                        has_sys = True
                        other_slots["system"].append(_sha16(_stable_json(row.get("system") or row.get("system_prompt"))))
                    for item in (row.get("tools") if isinstance(row.get("tools"), list) else ()):
                        if isinstance(item, str) and item.strip():
                            _add_tool(item.split(None, 1)[0], item)
                        elif isinstance(item, dict) and item.get("name"):
                            _add_tool(str(item["name"]), _stable_json(item))
                    if not seen_first and isinstance(row.get("mcp_servers"), list):
                        for e in row["mcp_servers"]:
                            if isinstance(e, dict) and str(e.get("status") or "").lower() in ("failed", "error", "disconnected"):
                                if str(e.get("name") or "").strip():
                                    failed_srvs.add(_norm_server(str(e["name"])))
                elif not seen_first and row.get("system"):
                    has_sys = True
                    other_slots["system"].append(_sha16(_stable_json(row["system"])))

                if rtype == "assistant" and isinstance(row.get("message"), dict):
                    msg = row["message"]
                    for blk in (msg.get("content") if isinstance(msg.get("content"), list) else ()):
                        if isinstance(blk, dict) and blk.get("type") == "tool_use":
                            srv = _mcp_server(str(blk.get("name") or ""))
                            if srv:
                                called_srvs.add(srv)
                    usage = msg.get("usage") if isinstance(msg.get("usage"), dict) else None
                    if not usage:
                        continue
                    rid = str(row.get("requestId") or msg.get("id") or "")
                    if rid and rid in seen_ids:
                        continue
                    if rid:
                        seen_ids.add(rid)
                    cr = int(usage.get("cache_read_input_tokens") or 0)
                    cc = usage.get("cache_creation") if isinstance(usage.get("cache_creation"), dict) else {}
                    w1h = int(cc.get("ephemeral_1h_input_tokens") or 0)
                    w5m = int(cc.get("ephemeral_5m_input_tokens") or 0)
                    if w1h == 0 and w5m == 0:
                        w1h = int(usage.get("cache_creation_input_tokens") or 0)
                    cw = w1h + w5m
                    model = str(msg.get("model") or row.get("model") or "unknown")
                    cur_ttl = TTL_1H_SECONDS if w1h > w5m else (TTL_5M_SECONDS if w5m > 0 else last_ttl)
                    if cur_ttl > 0.0:
                        last_ttl = cur_ttl
                    if not seen_first:
                        seen_first = True
                        first_srvs = {sk for sk, _ in tool_data.values() if sk != "__builtin__"} | set(instr_data)
                        first_req = {"ts": ts, "model": model, "cr": cr, "w1h": w1h, "w5m": w5m, "cw": cw, "ttl": cur_ttl}
                    else:
                        if (pending_late and prev_cached >= 1024 and cw >= 1024 and model == prev_model
                                and ts is not None and prev_ts is not None and 0.0 <= (ts - prev_ts) <= prev_ttl):
                            rebuilt = min(cw, max(0, prev_cached - cr))
                            if rebuilt >= 1024 and (rebuilt / float(prev_cached)) >= 0.10:
                                share = rebuilt / float(len(pending_late))
                                for lsrv in pending_late:
                                    late_breaks[lsrv].append((int(round(share)), share * _rewrite_units(model, w1h, w5m)))
                        pending_late.clear()
                    prev_cached, prev_ts, prev_model = cr + cw, ts, model
                    prev_ttl = cur_ttl if cur_ttl > 0.0 else TTL_1H_SECONDS
    except OSError:
        return None

    if first_req is None:
        return None
    tools_by_srv: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for tn in tool_order:
        sk, dig = tool_data[tn]
        tools_by_srv[sk].append((tn, dig))
    return {
        "session_id": path.stem, "mtime_ns": st.st_mtime_ns, "size": st.st_size,
        "is_subagent": is_sub, "cwd": cwd, "git_branch": git_branch, "cli_version": cli_version,
        "model": first_req["model"], "first_ts": first_req["ts"],
        "last_ts": last_ts if last_ts is not None else first_req["ts"],
        "first_cr": first_req["cr"], "first_w1h": first_req["w1h"], "first_w5m": first_req["w5m"],
        "first_cw": first_req["cw"], "first_ttl_s": first_req["ttl"],
        "last_ttl_s": last_ttl if last_ttl > 0.0 else first_req["ttl"],
        "has_system_slot": has_sys,
        "other_slots_digest": _sha16(_stable_json({k: v for k, v in sorted(other_slots.items())})),
        "tool_order_digest": _sha16(_stable_json([(t, tool_data[t][1]) for t in tool_order])),
        "instr_order_digest": _sha16(_stable_json([(s, instr_data[s]) for s in instr_order])),
        "tools_by_srv": {k: sorted(v) for k, v in tools_by_srv.items()},
        "instr_by_srv": dict(instr_data), "all_mcp_servers": sorted(first_srvs),
        "late_added_servers": sorted(late_srvs), "late_connect_breaks": dict(late_breaks),
        "called_servers": sorted(called_srvs), "init_failed_servers": sorted(failed_srvs),
        "req_meta": req_meta,
    }


def _wilson_lcb(successes: int, trials: int, z: float = WILSON_Z_95) -> float:
    if trials <= 0 or successes < 0 or successes > trials:
        return 0.0
    p, z2, n = successes / float(trials), z * z, float(trials)
    return max(0.0, (p + z2 / (2.0 * n) - z * math.sqrt((p * (1.0 - p) / n) + (z2 / (4.0 * n * n)))) / (1.0 + z2 / n))


def _calibrated_share(shares: Sequence[float]) -> float:
    valid = [min(1.0, max(0.0, float(v))) for v in shares if isinstance(v, (int, float)) and math.isfinite(v)]
    return min(KEEPWARM_REWRITE_SHARE, (sum(valid) + 5.0 * 0.45) / (len(valid) + 5.0)) if valid else 0.0


def evaluate_base_prefix_keepwarm(
    snapshots: Sequence[Mapping[str, Any]],
    *,
    now: Optional[float] = None,
    enabled: bool = True,
    tripped: bool = False,
    offset_s: float = 3300.0,
) -> dict[str, Any]:
    """Causal base-prefix keep-warm state-machine evaluation on a user's session bursts."""
    out = {
        "state": "OFF", "reason": "disabled", "at_risk": 0, "returned": 0,
        "p_shrunk": 0.0, "p_lcb": 0.0, "calibrated_overlap": 0.0,
        "median_base_tokens": 0, "expected_ev_ratio": 0.0,
    }
    if not enabled:
        return out
    if tripped:
        return dict(out, state="TRIPPED", reason="causal_tripwire")
    ordered = sorted(
        (s for s in snapshots if s.get("first_ts") is not None and s.get("last_ts") is not None and not s.get("is_subagent")),
        key=lambda s: (float(s["first_ts"]), str(s.get("session_id") or "")),
    )
    if not ordered:
        return dict(out, state="COLD_START", reason="no_sessions")
    eff_now = float(now) if now is not None else max(float(s["last_ts"]) for s in ordered)
    by_model: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for s in ordered:
        by_model[str(s.get("model") or "unknown")].append(s)

    min_after = max(offset_s, TTL_1H_SECONDS)
    at_risk = returned = 0
    overlaps: list[float] = []
    base_sizes: list[int] = []
    emp_saved = emp_ping = 0.0
    prices: list[price_ratios.Ratios] = []
    for seq in by_model.values():
        for i, prev in enumerate(seq):
            base_tok = int(prev.get("first_cr") or 0) + int(prev.get("first_cw") or 0)
            if base_tok < BASE_PREFIX_MIN_TOKENS or float(prev.get("last_ttl_s") or TTL_1H_SECONDS) < TTL_1H_SECONDS:
                continue
            start_ts = float(prev["last_ts"])
            cutoff = start_ts + offset_s + TTL_1H_SECONDS
            if cutoff > eff_now:
                continue
            nxt = next((seq[j] for j in range(i + 1, len(seq)) if float(seq[j]["first_ts"]) >= start_ts), None)
            end_ts = float(nxt["first_ts"]) if nxt is not None else None
            if end_ts is not None and end_ts <= start_ts + offset_s:
                continue
            at_risk += 1
            base_sizes.append(base_tok)
            price = price_ratios.ratios(prev.get("model"))
            prices.append(price)
            emp_ping += base_tok * price.read + KEEPWARM_PING_FRESH + KEEPWARM_PING_OUTPUT_EST * price.output
            if nxt is not None and end_ts is not None and start_ts + min_after < end_ts <= cutoff:
                same_pfx = (
                    prev.get("tool_order_digest") == nxt.get("tool_order_digest")
                    and prev.get("instr_order_digest") == nxt.get("instr_order_digest")
                    and prev.get("other_slots_digest") == nxt.get("other_slots_digest")
                )
                nxt_cw = int(nxt.get("first_cw") or 0)
                if same_pfx and nxt_cw > 0:
                    reus = min(base_tok, nxt_cw)
                    returned += 1
                    overlaps.append(reus / float(base_tok))
                    emp_saved += reus * (price.write_1h - price.read)

    if at_risk < KEEPWARM_MIN_AT_RISK:
        return dict(out, state="COLD_START", reason="insufficient_closed_windows", at_risk=at_risk, returned=returned)
    med_base = sorted(base_sizes)[len(base_sizes) // 2]
    p_shrunk = returned / float(at_risk + KEEPWARM_PRIOR_NO_RETURN)
    p_lcb = _wilson_lcb(returned, at_risk)
    share = _calibrated_share(overlaps)
    typical = price_ratios.Ratios(*(sum(column) / len(prices) for column in zip(*prices)))
    ping_u = med_base * typical.read + KEEPWARM_PING_FRESH + KEEPWARM_PING_OUTPUT_EST * typical.output
    avoided_u = med_base * share * (typical.write_1h - typical.read)
    base_res = {
        "at_risk": at_risk, "returned": returned, "p_shrunk": round(p_shrunk, 4),
        "p_lcb": round(p_lcb, 4), "calibrated_overlap": round(share, 4),
        "median_base_tokens": med_base, "expected_ev_ratio": round((p_shrunk * avoided_u / ping_u) if ping_u > 0 else 0.0, 3),
    }
    if share <= 0.0:
        return dict(base_res, state="PREFIX_UNSTABLE", reason="no_stable_prefix_reuse_in_bursts")
    if p_shrunk * avoided_u < KEEPWARM_MARGIN * ping_u or p_lcb * avoided_u < KEEPWARM_LCB_MARGIN * ping_u or emp_saved <= emp_ping:
        return dict(base_res, state="CALIBRATED_ABSTAIN", reason="ev_below_calibrated_margin")
    return dict(base_res, state="ELIGIBLE_PING", reason="calibrated_ev_clears_margin")


def _classify_ident_pair(cur: Mapping[str, Any], prev: Mapping[str, Any], gap_s: Optional[float]) -> str:
    cm, pm = cur.get("req_meta") or {}, prev.get("req_meta") or {}
    pt, ct = float(prev.get("last_ttl_s") or 0.0), float(cur.get("first_ttl_s") or 0.0)
    if (pt == TTL_5M_SECONDS and gap_s is not None and gap_s > TTL_5M_SECONDS) or (pt > 0.0 and ct > 0.0 and pt != ct):
        return "ttl_mismatch_or_5m_expiry"
    if cm.get("service_tier") != pm.get("service_tier") or cm.get("speed") != pm.get("speed") or cm.get("thinking") != pm.get("thinking"):
        return "model_or_variant_diff"
    if cm.get("betas") != pm.get("betas") or (cur.get("cli_version") and prev.get("cli_version") and cur["cli_version"] != prev["cli_version"]):
        return "beta_headers_diff"
    if cm.get("tool_choice") != pm.get("tool_choice"):
        return "tool_choice_diff"
    if (not cur.get("has_system_slot") or not prev.get("has_system_slot")) and (
        (cur.get("cwd") and prev.get("cwd") and cur["cwd"] != prev["cwd"])
        or (cur.get("git_branch") and prev.get("git_branch") and cur["git_branch"] != prev["git_branch"])
    ):
        return "uncaptured_cwd_or_branch_diff"
    return "uncaptured_prefix_or_provider_eviction"


def _server_state_and_rec(row: Mapping[str, Any]) -> tuple[str, bool, str]:
    if row["late_connect_sessions"] > 0 or row["late_connect_breaks"] > 0:
        state = "LATE_CONNECT"
    elif row["flap_pairs"] > 0:
        state = "FLAPPING_SET"
    elif row["tool_drift_pairs"] > 0:
        state = "TOOL_DRIFT"
    elif row["instr_drift_pairs"] > 0:
        state = "INSTRUCTIONS_DRIFT"
    elif row["reordered_pairs"] > 0:
        state = "REORDERED_ONLY"
    else:
        state = "STABLE"
    ctrl = state in ("FLAPPING_SET", "LATE_CONNECT", "INSTRUCTIONS_DRIFT") and not row["called_in_window"]
    recs = {
        "TOOL_DRIFT": "Server returns dynamic tool lists/descriptions; defer via Tool Search (`apply-safe`) or stabilize schemas.",
        "INSTRUCTIONS_DRIFT": "Server injects volatile startup instructions; remove dynamic text or disable if unused.",
        "REORDERED_ONLY": "Host-owned connection-order drift; disabling unused concurrent servers shrinks reordering surface.",
        "STABLE": "Stable across observed sessions.",
    }
    if state in ("FLAPPING_SET", "LATE_CONNECT"):
        rec = ("Disable unused flapping/late MCP server via `measure.py apply-safe` to stabilize cross-session cache reuse."
               if not row["called_in_window"]
               else "Server is actively used but flaps or connects late; stabilize startup or move to a consistent user-level set.")
    else:
        rec = recs[state]
    return state, ctrl, rec


def _analyze_snapshots(
    snapshots: Sequence[Mapping[str, Any]],
    *,
    price_fn: Optional[Callable[[str, int, int, int], float]] = None,
) -> dict[str, Any]:
    """Canonical pure analyzer over extracted session snapshots."""
    pricer = price_fn or _default_price_usd
    ordered = sorted(
        snapshots,
        key=lambda s: (0 if s.get("first_ts") is not None else 1, float(s["first_ts"] or 0.0), str(s.get("session_id") or "")),
    )
    mcp_classes = {k: {"pairs": 0, "tokens": 0, "units": 0.0, "usd": 0.0} for k in MCP_CLASSES}
    ident_causes = {k: {"pairs": 0, "tokens": 0, "units": 0.0, "usd": 0.0} for k in IDENTICAL_SUBCAUSES}
    srv_stats: dict[str, dict[str, Any]] = {}

    def _srv(name: str) -> dict[str, Any]:
        return srv_stats.setdefault(name, {
            "server": name, "flap_pairs": 0, "same_cwd_flap_pairs": 0, "cross_cwd_flap_pairs": 0,
            "late_connect_sessions": 0, "late_connect_breaks": 0, "init_failed_sessions": 0,
            "tool_drift_pairs": 0, "instr_drift_pairs": 0, "reordered_pairs": 0,
            "called_in_window": False, "lost_reuse_tokens": 0, "lost_reuse_units": 0.0, "lost_reuse_usd": 0.0,
        })

    def _charge(names: Sequence[str], field: str, cw: int, lost_u: float, lost_usd: float, same_cwd: Optional[bool] = None) -> None:
        share_n = max(1, len(names))
        for nm in names:
            sr = _srv(nm)
            sr[field] += 1
            if same_cwd is not None:
                sr["same_cwd_flap_pairs" if same_cwd else "cross_cwd_flap_pairs"] += 1
            sr["lost_reuse_tokens"] += int(round(cw / float(share_n)))
            sr["lost_reuse_units"] += lost_u / float(share_n)
            sr["lost_reuse_usd"] += lost_usd / float(share_n)

    for s in ordered:
        for nm in s.get("all_mcp_servers") or ():
            _srv(nm)
        for nm in s.get("called_servers") or ():
            _srv(nm)["called_in_window"] = True
        for nm in s.get("init_failed_servers") or ():
            _srv(nm)["init_failed_sessions"] += 1
        for nm in s.get("late_added_servers") or ():
            _srv(nm)["late_connect_sessions"] += 1
        for nm, brks in (s.get("late_connect_breaks") or {}).items():
            sr = _srv(nm)
            sr["late_connect_breaks"] += len(brks)
            for tok, units in brks:
                sr["lost_reuse_tokens"] += int(tok)
                sr["lost_reuse_units"] += float(units)
                sr["lost_reuse_usd"] += pricer(str(s.get("model") or ""), int(tok), int(tok), 0)

    last_by_key: dict[tuple[str, bool], Mapping[str, Any]] = {}
    warm_pairs = cold_first_requests = 0
    warm_pair_details: list[dict[str, Any]] = []
    for cur in ordered:
        key = (str(cur.get("model") or ""), bool(cur.get("is_subagent")))
        prev = last_by_key.get(key)
        cw, w1h, w5m = int(cur.get("first_cw") or 0), int(cur.get("first_w1h") or 0), int(cur.get("first_w5m") or 0)
        gap_s = (float(cur["first_ts"]) - float(prev["last_ts"])) if (
            prev is not None and cur.get("first_ts") is not None and prev.get("last_ts") is not None
            and float(cur["first_ts"]) >= float(prev["last_ts"])
        ) else None
        if gap_s is not None and gap_s <= TTL_1H_SECONDS and prev is not None and cw > 0:
            warm_pairs += 1
            lost_u = cw * _rewrite_units(cur.get("model"), w1h, w5m)
            lost_usd = pricer(str(cur.get("model") or ""), cw, w1h, w5m)
            same_cwd = bool(cur.get("cwd") and prev.get("cwd") and cur["cwd"] == prev["cwd"])
            if cur.get("tool_order_digest") != prev.get("tool_order_digest") or cur.get("instr_order_digest") != prev.get("instr_order_digest"):
                cs, ps = set(cur.get("all_mcp_servers") or ()), set(prev.get("all_mcp_servers") or ())
                if cs != ps:
                    cls = "mcp_different_server_set"
                    _charge(sorted(cs ^ ps), "flap_pairs", cw, lost_u, lost_usd, same_cwd=same_cwd)
                elif cur.get("tools_by_srv") != prev.get("tools_by_srv"):
                    cls = "mcp_tool_list_or_desc_drift"
                    ct, pt = cur.get("tools_by_srv") or {}, prev.get("tools_by_srv") or {}
                    _charge(sorted(k for k in (set(ct) | set(pt)) if k != "__builtin__" and ct.get(k) != pt.get(k)), "tool_drift_pairs", cw, lost_u, lost_usd)
                elif cur.get("instr_by_srv") != prev.get("instr_by_srv"):
                    cls = "mcp_instructions_text_drift"
                    ci, pi = cur.get("instr_by_srv") or {}, prev.get("instr_by_srv") or {}
                    _charge(sorted(k for k in (set(ci) | set(pi)) if ci.get(k) != pi.get(k)), "instr_drift_pairs", cw, lost_u, lost_usd)
                else:
                    cls = "mcp_same_servers_reordered"
                    for nm in sorted(cs):
                        _srv(nm)["reordered_pairs"] += 1
                mc = mcp_classes[cls]
                mc["pairs"] += 1; mc["tokens"] += cw; mc["units"] += lost_u; mc["usd"] += lost_usd
                warm_pair_details.append({"session_id": cur["session_id"], "cause": cls, "tokens": cw, "units": round(lost_u, 2)})
            elif cur.get("other_slots_digest") == prev.get("other_slots_digest"):
                isc = _classify_ident_pair(cur, prev, gap_s)
                ir = ident_causes[isc]
                ir["pairs"] += 1; ir["tokens"] += cw; ir["units"] += lost_u; ir["usd"] += lost_usd
                warm_pair_details.append({"session_id": cur["session_id"], "cause": isc, "tokens": cw, "units": round(lost_u, 2)})
        elif cw > 0:
            cold_first_requests += 1
        if cur.get("last_ts") is not None and (prev is None or prev.get("last_ts") is None or float(cur["last_ts"]) >= float(prev["last_ts"])):
            last_by_key[key] = cur

    servers_out = []
    for row in srv_stats.values():
        state, ctrl, rec = _server_state_and_rec(row)
        servers_out.append({
            **row, "state": state, "controllable": ctrl, "recommendation": rec,
            "lost_reuse_units": round(row["lost_reuse_units"], 2), "lost_reuse_usd": round(row["lost_reuse_usd"], 4),
        })
    servers_out.sort(key=lambda r: (-r["lost_reuse_units"], r["server"]))
    for b in (*mcp_classes.values(), *ident_causes.values()):
        b["units"], b["usd"] = round(b["units"], 2), round(b["usd"], 4)
    return {
        "schema_version": 1, "sessions_analyzed": len(ordered), "warm_pairs": warm_pairs,
        "cold_first_requests": cold_first_requests, "mcp_breakdown": mcp_classes,
        "identical_prefix_rewrites": ident_causes, "servers": servers_out,
        "base_prefix_keepwarm": evaluate_base_prefix_keepwarm(ordered),
        "warm_pair_details": warm_pair_details[:50],
    }


def analyze_user_sessions(
    paths: Sequence[Path],
    *,
    price_fn: Optional[Callable[[str, int, int, int], float]] = None,
    state_path: Optional[Path] = None,
    max_files: int = MAX_FILES_DEFAULT,
) -> dict[str, Any]:
    """Scan transcripts with optional crash-consistent fingerprint cache (parity-exact)."""
    bounded = [Path(p) for p in paths][:max_files]
    cached: dict[str, dict[str, Any]] = {}
    prev_gen = 0
    if state_path is not None and not state_path.is_symlink() and state_path.is_file():
        try:
            raw = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and raw.get("state") == "READY" and isinstance(raw.get("entries"), dict):
                prev_gen, cached = int(raw.get("generation") or 0), raw["entries"]
        except (OSError, ValueError, TypeError):
            cached = {}

    snapshots: list[dict[str, Any]] = []
    new_entries: dict[str, dict[str, Any]] = {}
    for p in bounded:
        try:
            if not p.is_file() or p.is_symlink():
                continue
            st = p.stat()
            hit = cached.get(str(p))
            snap = hit if (isinstance(hit, dict) and hit.get("mtime_ns") == st.st_mtime_ns and hit.get("size") == st.st_size) else _extract_session_snapshot(p)
        except OSError:
            snap = None
        if snap is not None:
            snapshots.append(snap)
            new_entries[str(p)] = snap
    if state_path is not None and not state_path.is_symlink():
        atomic_write_json(state_path, {"schema_version": 1, "state": "READY", "generation": prev_gen + 1, "entries": new_entries})
    return _analyze_snapshots(snapshots, price_fn=price_fn)


def plan_stabilize_items(
    facade, scope: dict[str, Any], data: dict[str, Any], components: dict[str, Any],
    tools: set[str], tools_known: bool, targets, already_planned_servers: set[str],
    *, analysis: Optional[dict[str, Any]] = None, days: int = 30,
) -> list[dict[str, Any]]:
    """Recommend disabling unused flapping/late user-level MCP servers via apply-safe."""
    if not tools_known:
        return []
    if analysis is None:
        try:
            files = [Path(row[0]) for row in facade._find_all_jsonl_files(days=days)]
        except Exception:
            files = []
        if not files:
            return []
        sp = (facade.SNAPSHOT_DIR / STATE_FILENAME) if getattr(facade, "SNAPSHOT_DIR", None) else None
        analysis = analyze_user_sessions(files, price_fn=_facade_price_fn(facade), state_path=sp)

    mcp_servers = data.get("mcpServers") if isinstance(data.get("mcpServers"), dict) else {}
    if not mcp_servers:
        return []
    inventory, docs = components.get("mcp_tools") or {}, targets.dependencies(facade, data)
    called_norm = {_norm_alnum(t.split("__", 2)[1]) for t in tools if isinstance(t, str) and t.startswith("mcp__") and len(t.split("__", 2)) == 3}
    by_norm = {_norm_alnum(row["server"]): row for row in analysis.get("servers") or ()}
    items: list[dict[str, Any]] = []
    for name in sorted(mcp_servers):
        if name in already_planned_servers or _norm_alnum(name) in called_norm:
            continue
        row = by_norm.get(_norm_alnum(name))
        if not row or not row.get("controllable"):
            continue
        events = int(row.get("flap_pairs") or 0) + int(row.get("late_connect_sessions") or 0) + int(row.get("instr_drift_pairs") or 0)
        lost_tok = int(row.get("lost_reuse_tokens") or 0)
        if events < 2 and lost_tok < 10_000:
            continue
        target = targets.server_target(facade, name, scope, data, docs, inventory)
        if not target:
            continue
        lost_usd, lost_u = float(row.get("lost_reuse_usd") or 0.0), float(row.get("lost_reuse_units") or 0.0)
        items.append({
            "id": "stabilize_mcp:" + name, "kind": "stabilize_mcp",
            "label": "Stabilize MCP set: disable flapping server " + name,
            "tokens_per_request": None, "lost_reuse_tokens": lost_tok, "lost_reuse_units": round(lost_u, 2),
            "net_usd_month": round(lost_usd, 4) if lost_usd > 0 else None, "own_cost_usd_month": 0.0,
            "target_scope": target,
            "basis": f"{row['state'].lower().replace('_', ' ')}: 0 uses in {days}d, broke cache reuse in {events} event(s) (~{lost_tok:,} tokens, ~{lost_u:,.0f} units lost)",
            "undo": "measure.py apply-safe --undo <receipt_id>", "default_selected": True,
        })
    return items


def record_mcp_cache_saving(
    db_path: Path, *, session_id: str, tokens_saved: int, cost_saved_usd: float,
    tier: str, detail: str, model: str = "", dedup_key: str = "", loss: bool = False,
) -> dict[str, Any]:
    """Idempotently record a measured or estimated MCP cache-stability saving in trends.db.
    `loss` books both amounts as negative."""
    if tier not in ("measured", "estimated"):
        return {"recorded": False, "reason": "invalid_tier", "changes": 0}
    if (not session_id or not isinstance(tokens_saved, int) or isinstance(tokens_saved, bool) or tokens_saved <= 0
            or not isinstance(cost_saved_usd, (int, float)) or isinstance(cost_saved_usd, bool)
            or not math.isfinite(cost_saved_usd) or cost_saved_usd < 0.0):
        return {"recorded": False, "reason": "invalid_input", "changes": 0}
    if loss:
        tokens_saved, cost_saved_usd = -tokens_saved, -cost_saved_usd
    event_type = MCP_MEASURED_EVENT_TYPE if tier == "measured" else CACHE_ESTIMATED_EVENT_TYPE
    try:
        path = Path(db_path)
        if path.is_symlink() or not path.parent.exists():
            return {"recorded": False, "reason": "invalid_db_path", "changes": 0}
        try:
            from credential_patterns import redact_credentials
            safe_detail = redact_credentials(str(detail or ""))
        except Exception:
            safe_detail = str(detail or "")
        tag = f"[tier:{tier}]" + (f" [key:{dedup_key}]" if dedup_key else "")
        safe_detail = f"{safe_detail} {tag}".strip()[:400]
        ts = datetime.now(timezone.utc).isoformat()
        conn = sqlite3.connect(str(path), timeout=0.5)
        try:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS savings_events (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "timestamp TEXT NOT NULL, event_type TEXT NOT NULL, tokens_saved INTEGER NOT NULL DEFAULT 0, "
                "cost_saved_usd REAL NOT NULL DEFAULT 0.0, session_id TEXT, session_uuid TEXT, "
                "detail TEXT, model TEXT, unjoinable INTEGER DEFAULT 0)"
            )
            existing = conn.execute(
                "SELECT id FROM savings_events WHERE event_type = ? AND session_id = ? AND detail = ? LIMIT 1",
                (event_type, session_id, safe_detail),
            ).fetchone()
            if existing is not None:
                return {"recorded": True, "idempotent_hit": True, "event_type": event_type, "row_id": int(existing[0]), "changes": 0}
            cols = {row[1] for row in conn.execute("PRAGMA table_info(savings_events)")}
            if "model" in cols and "session_uuid" in cols:
                cur = conn.execute(
                    "INSERT INTO savings_events (timestamp, event_type, tokens_saved, cost_saved_usd, "
                    "session_id, session_uuid, detail, model) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (ts, event_type, int(tokens_saved), round(float(cost_saved_usd), 6), session_id, session_id, safe_detail, str(model or "")),
                )
            else:
                cur = conn.execute(
                    "INSERT INTO savings_events (timestamp, event_type, tokens_saved, cost_saved_usd, "
                    "session_id, detail) VALUES (?, ?, ?, ?, ?, ?)",
                    (ts, event_type, int(tokens_saved), round(float(cost_saved_usd), 6), session_id, safe_detail),
                )
            changes, row_id = int(cur.rowcount or 0), int(cur.lastrowid or 0)
            conn.commit()
            check = conn.execute("SELECT id, tokens_saved FROM savings_events WHERE id = ? AND event_type = ?", (row_id, event_type)).fetchone()
            if changes <= 0 or check is None or int(check[1]) != int(tokens_saved):
                return {"recorded": False, "reason": "readback_failed", "changes": 0}
            return {"recorded": True, "idempotent_hit": False, "event_type": event_type, "row_id": row_id, "changes": changes}
        finally:
            conn.close()
    except Exception:
        return {"recorded": False, "reason": "db_error", "changes": 0}


def book_post_apply_savings(
    facade, paths: Sequence[Path], receipts: Sequence[Mapping[str, Any]], *, db_path: Optional[Path] = None,
) -> dict[str, Any]:
    """Book verified `mcp_cache_reuse_measured` events for active `stabilize_mcp` receipts."""
    target_db = Path(db_path) if db_path is not None else getattr(facade, "TRENDS_DB", None)
    if target_db is None:
        return {"booked": 0, "idempotent_hits": 0, "tokens": 0, "usd": 0.0}
    undone = {
        (str(r["undo_of"]), str(it.get("id") or ""))
        for r in receipts if r.get("undo_of") and r.get("ok")
        for it in (r.get("items") or ()) if it.get("ok")
    }
    active_apps = [
        {"receipt_id": str(r.get("receipt_id") or ""), "server": _norm_server(str(it["id"]).split(":", 1)[1]), "applied_ts": ts}
        for r in receipts if r.get("status") == "complete" and (ts := _parse_ts(r.get("ts"))) is not None
        for it in (r.get("items") or ())
        if it.get("kind") == "stabilize_mcp" and it.get("ok") and (str(r.get("receipt_id") or ""), str(it.get("id") or "")) not in undone
    ]
    if not active_apps:
        return {"booked": 0, "idempotent_hits": 0, "tokens": 0, "usd": 0.0}

    snaps = sorted(
        (s for s in (_extract_session_snapshot(Path(p)) for p in paths) if s is not None),
        key=lambda s: (float(s["first_ts"] or 0.0), s["session_id"]),
    )
    pricer = _facade_price_fn(facade)
    booked = idemp = tot_tok = 0
    tot_usd = 0.0
    last_by_key: dict[tuple[str, bool], dict[str, Any]] = {}
    before: dict[tuple[tuple[str, bool], str], list[int]] = {}     # [reused, whole prefix] with the server on
    for cur in snaps:
        key = (str(cur["model"]), bool(cur["is_subagent"]))
        prev, ts = last_by_key.get(key), cur.get("first_ts")
        if prev is not None and ts is not None and prev.get("last_ts") is not None:
            if 0.0 <= float(ts) - float(prev["last_ts"]) <= TTL_1H_SECONDS:
                both = set(cur.get("all_mcp_servers") or ()) | set(prev.get("all_mcp_servers") or ())
                for a in active_apps:
                    if float(ts) < a["applied_ts"] and a["server"] in both:
                        seen = before.setdefault((key, a["server"]), [0, 0])
                        seen[0] += int(cur.get("first_cr") or 0)
                        seen[1] += int(cur.get("first_cr") or 0) + int(cur.get("first_cw") or 0)
            gap = float(ts) - float(prev["last_ts"])
            if 0.0 <= gap <= TTL_1H_SECONDS:
                matched = [
                    a for a in active_apps
                    if float(ts) > a["applied_ts"]
                    and a["server"] not in (cur.get("all_mcp_servers") or ())
                    and a["server"] not in (prev.get("all_mcp_servers") or ())
                    and before.get((key, a["server"]), (0, 0))[1] > 0
                ]
                # What this start reused beyond the usual share with the server on. That share has cold
                # starts in it, so a cold or weaker start now counts as a loss.
                usual = max((r / whole for r, whole in (before[(key, a["server"])] for a in matched)), default=0.0)
                hit = int(cur.get("first_cr") or 0)
                reused = round(hit - usual * (hit + int(cur.get("first_cw") or 0)))
                if matched and reused != 0:
                    size, loss = abs(reused), reused < 0
                    usd = pricer(str(cur["model"]), size, size, 0) * (-1 if loss else 1)
                    srvs = ",".join(sorted({a["server"] for a in matched})[:3])
                    res = record_mcp_cache_saving(
                        target_db, session_id=str(cur["session_id"]), tokens_saved=size, loss=loss,
                        cost_saved_usd=abs(usd), tier="measured",
                        detail=f"Stabilized MCP set ({srvs}) " + ("less reuse than before" if loss else "warm cache hit"),
                        model=str(cur["model"]), dedup_key=f"mcp_stab:{matched[0]['receipt_id'][:12]}:{cur['session_id']}",
                    )
                    if res.get("recorded"):
                        if res.get("idempotent_hit"):
                            idemp += 1
                        else:
                            booked += 1; tot_tok += reused; tot_usd += usd
        if cur.get("last_ts") is not None and (prev is None or prev.get("last_ts") is None or float(cur["last_ts"]) >= float(prev["last_ts"])):
            last_by_key[key] = cur
    return {"booked": booked, "idempotent_hits": idemp, "tokens": tot_tok, "usd": round(tot_usd, 6)}


def print_savings_lines(summary: Mapping[str, Any], est_cents: Mapping[str, int], period: str, money: Callable[[int], str]) -> None:
    meas = (summary.get("by_category") or {}).get(MCP_MEASURED_EVENT_TYPE)
    if meas and int(meas.get("events") or 0) > 0:
        ev = int(meas["events"])
        print(f"  + MCP cache reuse (stabilized): ~${max(0.0, float(meas.get('cost_saved_usd') or 0.0)):.2f} ({ev:,} {'follow-on start' if ev == 1 else 'follow-on starts'}, {int(meas.get('tokens_saved') or 0):,} tokens) [measured]")
    est = summary.get("cache_prefix_stabilized_estimated") or {}
    if est and int(est.get("events") or 0) > 0:
        ev = int(est["events"])
        c = est_cents.get("cache_prefix_stabilized_estimated")
        amt = money(c) if c is not None else f"{max(0.0, float(est.get('cost_saved_usd') or 0.0)):.2f}"
        print(f"  + est. cache prefix stabilized: ~${amt}{period} ({ev:,} {'event' if ev == 1 else 'events'}) [estimated]")


def format_cli_report(analysis: Mapping[str, Any]) -> str:
    lines = [
        f"MCP Cache Stability Audit (sessions={analysis['sessions_analyzed']}, warm_pairs={analysis['warm_pairs']}, cold_first_requests={analysis['cold_first_requests']})",
        "  MCP divergence breakdown (warm pairs):",
    ]
    for cls in MCP_CLASSES:
        r = analysis["mcp_breakdown"][cls]
        lines.append(f"    {cls:30} pairs={r['pairs']:4} tokens={r['tokens']:10,} units={r['units']:10.2f} usd=${r['usd']:.4f}")
    ir = analysis["identical_prefix_rewrites"]
    if any(ir[k]["pairs"] > 0 for k in IDENTICAL_SUBCAUSES):
        lines.append("  Identical-prefix rewrites (non-prefix metadata diff):")
        for k in IDENTICAL_SUBCAUSES:
            if ir[k]["pairs"] > 0:
                r = ir[k]
                lines.append(f"    {k:38} pairs={r['pairs']:4} units={r['units']:10.2f} usd=${r['usd']:.4f}")
    flapping = [s for s in analysis["servers"] if s["state"] != "STABLE"]
    if flapping:
        lines.append("  Per-server MCP cache impact:")
        for s in flapping[:12]:
            lines.append(
                f"    {s['server']:24} state={s['state']:18} flaps={s['flap_pairs']} late={s['late_connect_sessions']} "
                f"lost_units={s['lost_reuse_units']:9.1f} (${s['lost_reuse_usd']:.4f}) [{'apply-safe' if s['controllable'] else 'advisory'}]"
            )
    bkw = analysis["base_prefix_keepwarm"]
    lines.append(
        f"  Base-prefix keep-warm (burst cold starts): state={bkw['state']} reason={bkw['reason']} "
        f"at_risk={bkw['at_risk']} returned={bkw['returned']} p_lcb={bkw['p_lcb']:.4f} ev_ratio={bkw['expected_ev_ratio']:.2f}x"
    )
    return "\n".join(lines) + "\n"


def main(facade, args: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="measure.py mcp-stability")
    parser.add_argument("--days", type=int, default=30)
    parser.add_argument("--json", action="store_true", dest="as_json")
    parser.add_argument("--book", action="store_true", help="Book verified post-apply measured reuse events.")
    opts = parser.parse_args(args)
    files = [Path(row[0]) for row in facade._find_all_jsonl_files(days=opts.days)]
    sp = (facade.SNAPSHOT_DIR / STATE_FILENAME) if getattr(facade, "SNAPSHOT_DIR", None) else None
    analysis = analyze_user_sessions(files, price_fn=_facade_price_fn(facade), state_path=sp)
    if opts.book:
        from _measure import apply_safe
        analysis["booking"] = book_post_apply_savings(facade, files, apply_safe._receipts(facade))
    print(json.dumps(analysis, indent=2, sort_keys=True) if opts.as_json else format_cli_report(analysis), end="")
    return 0
