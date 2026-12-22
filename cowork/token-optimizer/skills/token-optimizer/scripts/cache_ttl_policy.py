#!/usr/bin/env python3
"""Unified, read-only cache-TTL & cache-break policy evaluator for existing approved controls.

Applies exact prompt-cache economics (65.22% 1h-vs-5m break-even, unrounded cost
comparisons, fail-closed unknown handling, tripwires) strictly through Token Optimizer's
existing approved control surfaces:
  1. Main-session TTL & override audit (advise-only; respects host-controlled Claude Code
     1h default and FORCE_PROMPT_CACHING_5M precedence; never auto-writes settings).
  2. Subagent TTL policy bridge (advise-only; honors FORCE_PROMPT_CACHING_5M, version floor
     >= 2.1.243, sticky declines, 200-request gate, 1.15x margin, 14-day negative tripwire).
  3. Keep-warm net-positive gate (only on 1h sessions with >60m cold rebuilds >= 100K,
     3x return-value margin, daily budget > 0, and 7-day / proof tripwires).
  4. Runtime within-TTL cache-break detection & tripwire (distinguishes avoidable same-model
     prefix breaks from compactions, gap expiries, and model switches).

Runs strictly off hook hot paths and outside hooks/module_runner.py mandatory bytecode
readiness (zero added hook latency, zero subprocesses, zero settings mutations).
Python 3.9+ stdlib only.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import sys
from typing import Any, Mapping, Optional, Sequence

from price_ratios import Prices, prices

TTL_5M_SECONDS = 300.0
TTL_1H_SECONDS = 3600.0

# Reference units: 1 = a millionth of a dollar. Every token is weighed by its own model's card
# (price_ratios), because cache reads cost 0.025x to 0.1x and one total can mix several models.

# Existing approved control thresholds (matching measure.py & _measure/keepwarm_auto.py)
SUBAGENT_CC_VERSION_FLOOR = (2, 1, 243)
SUBAGENT_MIN_REQUESTS = 200
SUBAGENT_ENABLE_MARGIN = 1.15
SUBAGENT_TRIPWIRE_MIN_DAYS = 14
SUBAGENT_STICKY_OFF = frozenset({"user-declined", "auto-reverted", "opted-out", "removed"})

MAIN_ADVICE_MIN_REQUESTS = 200
MAIN_ADVICE_MIN_SESSIONS = 5
MAIN_ADVICE_MARGIN = 1.15

KEEPWARM_MIN_CONTEXT = 100_000
KEEPWARM_REWRITE_SHARE = 0.73
KEEPWARM_MARGIN = 3.0
KEEPWARM_LCB_BREAK_EVEN_MARGIN = 1.25
KEEPWARM_MIN_AT_RISK = 20
KEEPWARM_TRIPWIRE_MIN_PINGS = 5
KEEPWARM_PING_FRESH = 1000
KEEPWARM_PING_OUTPUT_ALLOWANCE = 64
WILSON_Z_95 = 1.6448536269514722
CACHE_STABILITY_EVENT_TYPE = "cache_prefix_stabilized"

# Runtime within-TTL cache-break thresholds (compaction-safe)
CACHE_BREAK_MIN_TOKENS = 1024
CACHE_BREAK_MIN_DROP_FRACTION = 0.25
CACHE_BREAK_COMPACTION_CONTEXT_FLOOR = 0.85
CACHE_BREAK_TRIPWIRE_MIN_EVENTS = 2
CACHE_BREAK_TRIPWIRE_MIN_TOKENS = 10_000
CACHE_BREAK_TRIPWIRE_MIN_WRITE_SHARE = 0.05

_FALSEY_ENV = frozenset({"0", "false", "off", "no"})
_VALID_TTLS = frozenset({"5m", "1h"})
_SETTINGS_READ_CAP_BYTES = 1_000_000


def _nonneg_int(val: Any) -> int:
    if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val) or val < 0:
        return 0
    return int(val)


def _finite_float(val: Any) -> Optional[float]:
    if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val):
        return None
    return float(val)


def _parse_iso_ts(raw: Any) -> Optional[float]:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool) and math.isfinite(raw):
        return float(raw)
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def _safe_read_json_object(path: Optional[Path]) -> tuple[Optional[dict[str, Any]], str]:
    """Read a JSON object without following symlinks. Returns (data_or_None, status)."""
    if path is None:
        return {}, "absent"
    try:
        if path.is_symlink():
            return None, "symlink_rejected"
        if not path.exists():
            return {}, "absent"
        if path.stat().st_size > _SETTINGS_READ_CAP_BYTES:
            return None, "too_large"
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None, "non_object"
        return data, "ok"
    except (OSError, ValueError, RecursionError):
        return None, "unreadable"


def _norm_ttl(val: Any) -> Optional[str]:
    if not isinstance(val, str):
        return None
    low = val.strip().lower()
    if low in _VALID_TTLS:
        return low
    return None


def _parse_version_tuple(raw: Any) -> Optional[tuple[int, int, int]]:
    if isinstance(raw, (tuple, list)) and len(raw) >= 3 and all(isinstance(x, int) and not isinstance(x, bool) for x in raw[:3]):
        return (int(raw[0]), int(raw[1]), int(raw[2]))
    if isinstance(raw, str):
        parts = [p for p in raw.strip().lstrip("v").split(".") if p.isdigit()]
        if len(parts) >= 3:
            return (int(parts[0]), int(parts[1]), int(parts[2]))
    return None


def resolve_ttl_controls(
    *,
    env: Optional[Mapping[str, str]] = None,
    user_settings_path: Optional[Path] = None,
    external_settings_paths: Sequence[Path] = (),
    billing_mode: str = "subscription",
    runtime: str = "claude",
) -> dict[str, Any]:
    """Resolve effective main & subagent TTL controls read-only with exact precedence.

    Precedence (documented in measure.py & Claude Code):
      Main:     FORCE_PROMPT_CACHING_5M > CLAUDE_CODE_PROMPT_CACHE_TTL >
                ENABLE_PROMPT_CACHING_1H > external promptCacheTtl >
                user promptCacheTtl > host default (1h subscription / 5m api)
      Subagent: FORCE_PROMPT_CACHING_5M > CLAUDE_CODE_SUBAGENT_PROMPT_CACHE_TTL >
                external subagentPromptCacheTtl > user subagentPromptCacheTtl >
                host default (5m)

    Fails closed (settings_state="unknown") if any existing settings file is
    unreadable, malformed, non-object, or a symlink.
    """
    env_map = os.environ if env is None else env
    settings_state = "ok"

    external_main: Optional[str] = None
    external_sub: Optional[str] = None
    for ext_path in external_settings_paths:
        ext_data, status = _safe_read_json_object(ext_path)
        if status not in ("ok", "absent"):
            settings_state = "unknown"
            break
        if ext_data:
            if external_main is None and "promptCacheTtl" in ext_data:
                external_main = _norm_ttl(ext_data.get("promptCacheTtl")) or "unknown"
            if external_sub is None and "subagentPromptCacheTtl" in ext_data:
                external_sub = _norm_ttl(ext_data.get("subagentPromptCacheTtl")) or "unknown"

    user_data, u_status = _safe_read_json_object(user_settings_path)
    if u_status not in ("ok", "absent"):
        settings_state = "unknown"
        user_data = {}
    user_main = _norm_ttl((user_data or {}).get("promptCacheTtl")) if "promptCacheTtl" in (user_data or {}) else None
    if "promptCacheTtl" in (user_data or {}) and user_main is None:
        user_main = "unknown"
    user_sub = _norm_ttl((user_data or {}).get("subagentPromptCacheTtl")) if "subagentPromptCacheTtl" in (user_data or {}) else None
    if "subagentPromptCacheTtl" in (user_data or {}) and user_sub is None:
        user_sub = "unknown"

    force_5m = bool(str(env_map.get("FORCE_PROMPT_CACHING_5M") or "").strip())
    main_env_raw = str(env_map.get("CLAUDE_CODE_PROMPT_CACHE_TTL") or "").strip()
    sub_env_raw = str(env_map.get("CLAUDE_CODE_SUBAGENT_PROMPT_CACHE_TTL") or "").strip()
    enable_1h_raw = str(env_map.get("ENABLE_PROMPT_CACHING_1H") or "").strip().lower()
    enable_1h = bool(enable_1h_raw and enable_1h_raw not in _FALSEY_ENV)

    if runtime != "claude":
        return {
            "runtime": runtime, "billing_mode": billing_mode, "settings_state": settings_state,
            "force_5m_active": force_5m, "main_ttl": "automatic", "main_source": "host_default",
            "subagent_ttl": "automatic", "subagent_source": "host_default",
            "host_controlled_main": True, "subagent_env_or_external_locked": False,
        }

    # Main session TTL precedence
    if force_5m:
        main_ttl, main_src = "5m", "env:FORCE_PROMPT_CACHING_5M"
    elif main_env_raw:
        main_ttl = _norm_ttl(main_env_raw) or "unknown"
        main_src = "env:CLAUDE_CODE_PROMPT_CACHE_TTL"
    elif enable_1h:
        main_ttl, main_src = "1h", "env:ENABLE_PROMPT_CACHING_1H"
    elif external_main is not None:
        main_ttl, main_src = external_main, "external_settings"
    elif user_main is not None:
        main_ttl, main_src = user_main, "user_settings"
    else:
        main_ttl = "1h" if billing_mode == "subscription" else "5m"
        main_src = "host_default"

    # Subagent TTL precedence
    sub_locked = False
    if force_5m:
        sub_ttl, sub_src, sub_locked = "5m", "env:FORCE_PROMPT_CACHING_5M", True
    elif sub_env_raw:
        sub_ttl = _norm_ttl(sub_env_raw) or "unknown"
        sub_src, sub_locked = "env:CLAUDE_CODE_SUBAGENT_PROMPT_CACHE_TTL", True
    elif external_sub is not None:
        sub_ttl, sub_src, sub_locked = external_sub, "external_settings", True
    elif user_sub is not None:
        sub_ttl, sub_src = user_sub, "user_settings"
    else:
        sub_ttl, sub_src = "5m", "host_default"

    return {
        "runtime": runtime,
        "billing_mode": billing_mode,
        "settings_state": settings_state,
        "force_5m_active": force_5m,
        "main_ttl": main_ttl,
        "main_source": main_src,
        "subagent_ttl": sub_ttl,
        "subagent_source": sub_src,
        "host_controlled_main": (main_src == "host_default" and billing_mode == "subscription"),
        "subagent_env_or_external_locked": sub_locked,
    }


def _turn_gap_seconds(prev: Mapping[str, Any], cur: Mapping[str, Any]) -> Optional[float]:
    raw_gap = _finite_float(cur.get("gap_since_prev_seconds"))
    if raw_gap is not None and raw_gap >= 0:
        return raw_gap
    t0 = _parse_iso_ts(prev.get("timestamp"))
    t1 = _parse_iso_ts(cur.get("timestamp"))
    if t0 is not None and t1 is not None and t1 >= t0:
        return t1 - t0
    return None


def _turn_prices(turn: Mapping[str, Any]) -> Prices:
    writes = max(_nonneg_int(turn.get("cache_creation")),
                 _nonneg_int(turn.get("cache_creation_1h")) + _nonneg_int(turn.get("cache_creation_5m")))
    return prices(turn.get("model"), _nonneg_int(turn.get("input_tokens")) + _nonneg_int(turn.get("cache_read")) + writes)


def _turn_write_split(turn: Mapping[str, Any], fallback_ttl_s: float) -> tuple[int, int, int, float]:
    price = _turn_prices(turn)
    cw1 = _nonneg_int(turn.get("cache_creation_1h"))
    cw5 = _nonneg_int(turn.get("cache_creation_5m"))
    cw_tot = max(_nonneg_int(turn.get("cache_creation")), cw1 + cw5)
    if cw_tot <= 0:
        return 0, 0, 0, price.write_1h if fallback_ttl_s >= TTL_1H_SECONDS else price.write_5m
    if cw1 == 0 and cw5 == 0:
        if fallback_ttl_s >= TTL_1H_SECONDS:
            cw1 = cw_tot
        else:
            cw5 = cw_tot
    else:
        unsplit = cw_tot - (cw1 + cw5)
        if unsplit > 0:
            if fallback_ttl_s >= TTL_1H_SECONDS:
                cw1 += unsplit
            else:
                cw5 += unsplit
    mult = (cw1 * price.write_1h + cw5 * price.write_5m) / float(cw_tot)
    return cw_tot, cw1, cw5, mult


def detect_runtime_cache_breaks(
    turns: Sequence[Mapping[str, Any]],
    *,
    default_ttl_seconds: float = TTL_1H_SECONDS,
) -> dict[str, Any]:
    """Detect within-TTL, same-model, non-compaction prefix cache breaks from parsed turns.

    Compaction safety:
      - Explicitly skips turns marked `after_compaction` / `is_compaction` or with a
        higher `epoch_full` / `epoch_any`.
      - When parsing plain `parse_session_turns` dicts without compaction markers, requires
        `cur_full_input >= 0.85 * prev_cached` so context-shrinking compactions are NEVER
        misclassified as within-TTL cache breaks.
      - Separates model switches (`model_switch_events`) from avoidable same-model breaks.
    """
    break_events = 0
    rebuilt_tokens = 0
    wasted_units = 0.0
    model_switch_events = 0
    model_switch_rebuilt = 0
    total_write_tokens = 0
    events_summary: list[dict[str, Any]] = []

    prev: Optional[Mapping[str, Any]] = None
    prev_ttl_s = default_ttl_seconds

    for idx, turn in enumerate(turns):
        if not isinstance(turn, Mapping):
            continue
        cr = _nonneg_int(turn.get("cache_read"))
        inp = _nonneg_int(turn.get("input_tokens"))
        cw_tot, cw1, cw5, w_mult = _turn_write_split(turn, prev_ttl_s)
        total_write_tokens += cw_tot

        if prev is not None and cw_tot > 0:
            is_compact = bool(turn.get("after_compaction") or turn.get("is_compaction"))
            if not is_compact and "epoch_any" in turn and "epoch_any" in prev:
                is_compact = _nonneg_int(turn.get("epoch_any")) > _nonneg_int(prev.get("epoch_any"))
            if not is_compact and "epoch_full" in turn and "epoch_full" in prev:
                is_compact = _nonneg_int(turn.get("epoch_full")) > _nonneg_int(prev.get("epoch_full"))

            gap_s = _turn_gap_seconds(prev, turn)
            prev_cr = _nonneg_int(prev.get("cache_read"))
            prev_cw, _, _, _ = _turn_write_split(prev, prev_ttl_s)
            prev_cached = prev_cr + prev_cw
            cur_full_input = cr + cw_tot + inp

            if (
                not is_compact
                and gap_s is not None
                and gap_s <= prev_ttl_s
                and prev_cached >= CACHE_BREAK_MIN_TOKENS
                and cur_full_input >= CACHE_BREAK_COMPACTION_CONTEXT_FLOOR * prev_cached
            ):
                dropped = max(0, prev_cached - cr)
                rebuilt = min(cw_tot, dropped)
                if rebuilt >= CACHE_BREAK_MIN_TOKENS and (rebuilt / float(prev_cached)) >= CACHE_BREAK_MIN_DROP_FRACTION:
                    prev_model = str(prev.get("model") or "").strip().lower()
                    cur_model = str(turn.get("model") or "").strip().lower()
                    if prev_model and cur_model and prev_model != "unknown" and cur_model != "unknown" and prev_model != cur_model:
                        model_switch_events += 1
                        model_switch_rebuilt += rebuilt
                    else:
                        break_events += 1
                        rebuilt_tokens += rebuilt
                        waste_u = rebuilt * (w_mult - _turn_prices(turn).read)
                        wasted_units += waste_u
                        events_summary.append({
                            "turn_index": idx,
                            "gap_seconds": round(gap_s, 1),
                            "prev_cached": prev_cached,
                            "cache_read": cr,
                            "rebuilt_tokens": rebuilt,
                            "wasted_units": round(waste_u, 2),
                        })

        if cw1 > cw5:
            prev_ttl_s = TTL_1H_SECONDS
        elif cw5 > cw1:
            prev_ttl_s = TTL_5M_SECONDS
        prev = turn

    share = (rebuilt_tokens / float(total_write_tokens)) if total_write_tokens > 0 else 0.0
    tripped = (
        break_events >= CACHE_BREAK_TRIPWIRE_MIN_EVENTS
        or (rebuilt_tokens >= CACHE_BREAK_TRIPWIRE_MIN_TOKENS and share >= CACHE_BREAK_TRIPWIRE_MIN_WRITE_SHARE)
    )
    return {
        "break_events": break_events,
        "rebuilt_tokens": rebuilt_tokens,
        "wasted_reference_units": round(wasted_units, 2),
        "model_switch_events": model_switch_events,
        "model_switch_rebuilt_tokens": model_switch_rebuilt,
        "total_write_tokens": total_write_tokens,
        "break_share_of_writes": round(share, 4),
        "tripwire_tripped": tripped,
        "events_summary": events_summary,
    }


def _aggregate_session_metrics(
    sessions_turns: Sequence[Mapping[str, Any]],
    *,
    is_subagent_filter: Optional[bool],
) -> dict[str, Any]:
    """Accumulate exact unrounded TTL & gap metrics across Claude session turns."""
    sessions_count = 0
    requests = 0
    w1h = w5m = 0
    read_5_60_on_1h = 0
    write_5_60_on_5m_avoidable = 0
    unknown_gap_reqs = 0
    unknown_gap_reads = 0
    cold_rebuilds_gt_60m = 0
    cold_rebuild_gt_60m_tokens = 0
    cold_rebuild_gt_60m_units = 0.0
    cold_gt_60m_ping_units = 0.0
    units = dict.fromkeys(("premium_1h", "premium_5m", "saving_1h", "read_on_1h", "avoidable_5m", "unknown_reads"), 0.0)

    for sess in sessions_turns:
        if not isinstance(sess, Mapping):
            continue
        if str(sess.get("runtime") or "claude") != "claude":
            continue
        is_sub = bool(sess.get("is_subagent"))
        if is_subagent_filter is not None and is_sub != is_subagent_filter:
            continue
        turns = sess.get("turns") or []
        if not turns:
            continue
        sessions_count += 1
        prev: Optional[Mapping[str, Any]] = None
        prev_ttl_s = TTL_5M_SECONDS if is_sub else TTL_1H_SECONDS
        prev_was_1h = prev_ttl_s >= TTL_1H_SECONDS

        for turn in turns:
            if not isinstance(turn, Mapping):
                continue
            cr = _nonneg_int(turn.get("cache_read"))
            cw_tot, cw1, cw5, w_mult = _turn_write_split(turn, prev_ttl_s)
            if cr > 0 or cw_tot > 0:
                requests += 1
            w1h += cw1
            w5m += cw5
            price = _turn_prices(turn)
            premium, saving = price.write_1h - price.write_5m, price.write_5m - price.read
            units["premium_1h"] += cw1 * premium
            units["premium_5m"] += cw5 * premium
            units["saving_1h"] += cw1 * saving

            if prev is not None:
                is_compact = bool(turn.get("after_compaction") or turn.get("is_compaction"))
                gap_s = _turn_gap_seconds(prev, turn)
                prev_cached = _nonneg_int(prev.get("cache_read")) + _turn_write_split(prev, prev_ttl_s)[0]
                if not is_compact:
                    if gap_s is None and cr > 0 and prev_was_1h:
                        unknown_gap_reqs += 1
                        unknown_gap_reads += cr
                        units["unknown_reads"] += cr * saving
                    elif gap_s is not None and TTL_5M_SECONDS < gap_s <= TTL_1H_SECONDS:
                        if prev_was_1h and cr > 0:
                            read_5_60_on_1h += cr
                            units["read_on_1h"] += cr * saving
                        if (not prev_was_1h) and cw5 > 0 and prev_cached > 0:
                            write_5_60_on_5m_avoidable += min(cw5, prev_cached)
                            units["avoidable_5m"] += min(cw5, prev_cached) * saving
                    elif gap_s is not None and gap_s > TTL_1H_SECONDS and prev_was_1h and prev_cached >= KEEPWARM_MIN_CONTEXT:
                        dropped = max(0, prev_cached - cr)
                        rebuilt = min(cw_tot, dropped)
                        if rebuilt >= CACHE_BREAK_MIN_TOKENS:
                            cold_rebuilds_gt_60m += 1
                            cold_rebuild_gt_60m_tokens += rebuilt
                            cold_rebuild_gt_60m_units += rebuilt * (w_mult - price.read)
                            cold_gt_60m_ping_units += prev_cached * price.read + KEEPWARM_PING_FRESH * price.fresh + KEEPWARM_PING_OUTPUT_ALLOWANCE * price.output

            if cw1 > cw5:
                prev_ttl_s, prev_was_1h = TTL_1H_SECONDS, True
            elif cw5 > cw1:
                prev_ttl_s, prev_was_1h = TTL_5M_SECONDS, False
            prev = turn

    return {
        "sessions": sessions_count,
        "requests": requests,
        "write_1h_tokens": w1h,
        "write_5m_tokens": w5m,
        "read_5_60_on_1h_tokens": read_5_60_on_1h,
        "write_5_60_on_5m_avoidable_tokens": write_5_60_on_5m_avoidable,
        "unknown_gap_requests": unknown_gap_reqs,
        "unknown_gap_read_tokens": unknown_gap_reads,
        "cold_rebuilds_gt_60m": cold_rebuilds_gt_60m,
        "cold_rebuild_gt_60m_tokens": cold_rebuild_gt_60m_tokens,
        "cold_rebuild_gt_60m_units": cold_rebuild_gt_60m_units,
        "cold_gt_60m_ping_units": cold_gt_60m_ping_units,
        "units": units,
    }


def _evaluate_main_lever(controls: Mapping[str, Any], metrics: Mapping[str, Any]) -> tuple[dict[str, Any], list[str], list[str]]:
    tripwires: list[str] = []
    actions: list[str] = []
    w1h = int(metrics["write_1h_tokens"])
    w5m = int(metrics["write_5m_tokens"])
    lost_5_60 = int(metrics["read_5_60_on_1h_tokens"])
    avoid_5m = int(metrics["write_5_60_on_5m_avoidable_tokens"])
    unk_reqs = int(metrics["unknown_gap_requests"])
    unk_reads = int(metrics["unknown_gap_read_tokens"])
    reqs = int(metrics["requests"])
    sess_n = int(metrics["sessions"])

    # Exact unrounded math (never compare rounded figures!)
    units = metrics["units"]
    gross_5m_from_1h = units["premium_1h"]
    lost_cost_5m_from_1h = units["read_on_1h"]
    net_5m_from_1h = gross_5m_from_1h - lost_cost_5m_from_1h
    worst_net_5m_from_1h = net_5m_from_1h - units["unknown_reads"]

    premium_1h_from_5m = units["premium_5m"]
    saved_1h_from_5m = units["avoidable_5m"]
    net_1h_from_5m = saved_1h_from_5m - premium_1h_from_5m

    base = {
        "effective_ttl": controls["main_ttl"],
        "source": controls["main_source"],
        "requests": reqs,
        "sessions": sess_n,
        "write_1h_tokens": w1h,
        "write_5m_tokens": w5m,
        "read_5_60_tokens": lost_5_60,
        "break_even_ratio": round(units["premium_1h"] / units["saving_1h"], 6) if units["saving_1h"] > 0 else None,
        "observed_ratio": round(lost_5_60 / float(w1h), 6) if w1h > 0 else 0.0,
        "net_5m_downgrade_units": round(net_5m_from_1h, 2),
        "net_1h_upgrade_units": round(net_1h_from_5m, 2),
        "unknown_gap_requests": unk_reqs,
        "auto_mutate": False,
    }

    if controls["runtime"] != "claude":
        return dict(base, action="not_applicable", reason="non_claude_runtime"), tripwires, actions
    if controls["settings_state"] != "ok" or controls["main_ttl"] == "unknown":
        return dict(base, action="abstain", reason="unknown_settings_or_env"), tripwires, actions
    if reqs < MAIN_ADVICE_MIN_REQUESTS or sess_n < MAIN_ADVICE_MIN_SESSIONS:
        return dict(base, action="not_enough_data", reason=f"need >= {MAIN_ADVICE_MIN_REQUESTS} requests and >= {MAIN_ADVICE_MIN_SESSIONS} sessions"), tripwires, actions

    if controls["main_ttl"] == "5m":
        # Check whether a manual 5m override (FORCE_PROMPT_CACHING_5M / promptCacheTtl="5m") is hurting
        if controls["main_source"] != "host_default" and net_1h_from_5m > 0.0 and saved_1h_from_5m >= MAIN_ADVICE_MARGIN * premium_1h_from_5m:
            tripwires.append("main_5m_override_hurting")
            actions.append(
                f"Main-session 5m override ({controls['main_source']}) is losing ~${net_1h_from_5m / 1e6:,.2f}; "
                "unset FORCE_PROMPT_CACHING_5M / promptCacheTtl manually to restore 1h caching."
            )
            return dict(base, action="warn_override_hurting", reason="5m_override_loses_vs_1h"), tripwires, actions
        if controls["main_source"] == "host_default" and net_1h_from_5m > 0.0 and saved_1h_from_5m >= MAIN_ADVICE_MARGIN * premium_1h_from_5m:
            actions.append(
                f"API/credit 5m sessions would save ~${net_1h_from_5m / 1e6:,.2f} with 1h cache_control "
                "(manual client/env configuration only)."
            )
            return dict(base, action="advise_1h_manual", reason="1h_clears_margin_on_5m"), tripwires, actions
        return dict(base, action="keep_5m", reason="5m_fits_observed_gaps"), tripwires, actions

    # Effective TTL is 1h: fail closed if unknown gaps could flip the verdict
    if unk_reqs > 0 and net_5m_from_1h > 0.0 and worst_net_5m_from_1h <= 0.0:
        return dict(base, action="abstain", reason="unknown_gap_timestamps"), tripwires, actions

    # Unrounded comparison: 5m downgrade is favorable ONLY if net > 0 AND gross >= 1.15 * lost_cost
    if net_5m_from_1h > 0.0 and (lost_cost_5m_from_1h == 0.0 or gross_5m_from_1h >= MAIN_ADVICE_MARGIN * lost_cost_5m_from_1h):
        if controls["host_controlled_main"]:
            return dict(
                base, action="informational_5m_favorable",
                reason="rapid_workload_below_65pct_breakeven_but_main_ttl_host_controlled",
            ), tripwires, actions
        actions.append(
            f"Main-session 1h override ({controls['main_source']}) exceeds 5m cost by ~${net_5m_from_1h / 1e6:,.2f}; "
            "consider reverting to default TTL manually (never auto-changed)."
        )
        return dict(base, action="advise_review_1h_override", reason="1h_override_loses_vs_5m"), tripwires, actions

    return dict(base, action="keep_1h", reason="1h_pays_or_near_breakeven"), tripwires, actions


def _evaluate_subagent_lever(
    controls: Mapping[str, Any],
    metrics: Mapping[str, Any],
    subagent_state: Optional[Mapping[str, Any]],
) -> tuple[dict[str, Any], list[str], list[str]]:
    tripwires: list[str] = []
    actions: list[str] = []
    st = dict(subagent_state or {})
    reqs = int(metrics["requests"])
    w1h = int(metrics["write_1h_tokens"])
    w5m = int(metrics["write_5m_tokens"])
    realized_1h = int(metrics["read_5_60_on_1h_tokens"])
    avoidable_5m = int(metrics["write_5_60_on_5m_avoidable_tokens"])

    # Unrounded combined payoff matching _measure/cache_policy.py subagent_cache_payoff
    units = metrics["units"]
    premium_u = units["premium_5m"] + units["premium_1h"]
    saved_u = units["avoidable_5m"] + units["read_on_1h"]
    net_1h_u = saved_u - premium_u

    base = {
        "effective_ttl": controls["subagent_ttl"],
        "source": controls["subagent_source"],
        "requests": reqs,
        "saved_units": round(saved_u, 2),
        "premium_units": round(premium_u, 2),
        "net_1h_units": round(net_1h_u, 2),
        "auto_mutate": False,
    }

    if controls["runtime"] != "claude":
        return dict(base, action="not_applicable", reason="non_claude_runtime"), tripwires, actions
    if controls["settings_state"] != "ok" or controls["subagent_ttl"] == "unknown":
        return dict(base, action="abstain", reason="unknown_settings_or_env"), tripwires, actions
    if controls["subagent_env_or_external_locked"]:
        return dict(base, action="abstain", reason=f"locked_by_{controls['subagent_source']}"), tripwires, actions
    if st.get("opt_out_env"):
        return dict(base, action="abstain", reason="opted_out_by_env"), tripwires, actions
    marker_state = str(st.get("marker_state") or "")
    if marker_state in SUBAGENT_STICKY_OFF:
        return dict(base, action="abstain", reason=f"sticky_marker:{marker_state}"), tripwires, actions

    ver = _parse_version_tuple(st.get("claude_version"))
    if ver is None or ver < SUBAGENT_CC_VERSION_FLOOR:
        return dict(base, action="abstain", reason="claude_code_version_below_2_1_243_or_unknown"), tripwires, actions
    if reqs < SUBAGENT_MIN_REQUESTS:
        return dict(base, action="not_enough_data", reason=f"need >= {SUBAGENT_MIN_REQUESTS} subagent requests"), tripwires, actions

    if controls["subagent_ttl"] == "1h":
        post_days = _finite_float(st.get("post_enable_days"))
        if net_1h_u < 0.0 and (post_days is None or post_days >= SUBAGENT_TRIPWIRE_MIN_DAYS):
            tripwires.append("subagent_1h_negative_payoff")
            cmd = "measure.py subagent-cache disable" if marker_state == "set" else "remove subagentPromptCacheTtl from settings.json"
            actions.append(
                f"Subagent 1h cache is net negative (-${-net_1h_u / 1e6:,.2f}); turn off via `{cmd}`."
            )
            return dict(base, action="advise_disable", reason="1h_net_negative_over_window"), tripwires, actions
        return dict(base, action="keep_1h", reason="1h_paying_or_within_warmup_window"), tripwires, actions

    # Currently 5m: unrounded strict margin check (saved > 0 and saved >= 1.15 * premium)
    if saved_u > 0.0 and net_1h_u > 0.0 and saved_u >= SUBAGENT_ENABLE_MARGIN * premium_u:
        actions.append(
            f"Subagent 1h cache clears 1.15x margin (+${net_1h_u / 1e6:,.2f}); "
            "approve with `measure.py subagent-cache enable`."
        )
        return dict(base, action="advise_enable", reason="1h_clears_1_15x_margin"), tripwires, actions
    return dict(base, action="keep_5m", reason="1h_would_not_pay"), tripwires, actions


def _wilson_lower_bound(successes: int, trials: int, z: float = WILSON_Z_95) -> float:
    if (type(successes) is not int or type(trials) is not int or trials <= 0
            or not 0 <= successes <= trials or not math.isfinite(z) or z < 0):
        return 0.0
    p = successes / float(trials)
    z2 = z * z
    n = float(trials)
    denom = 1.0 + z2 / n
    center = p + z2 / (2.0 * n)
    radius = z * math.sqrt((p * (1.0 - p) / n) + (z2 / (4.0 * n * n)))
    return max(0.0, (center - radius) / denom)


def _evaluate_keepwarm_lever(
    controls: Mapping[str, Any],
    metrics: Mapping[str, Any],
    keepwarm_state: Optional[Mapping[str, Any]],
) -> tuple[dict[str, Any], list[str], list[str]]:
    tripwires: list[str] = []
    actions: list[str] = []
    kw = dict(keepwarm_state or {})
    rebuilds = int(metrics["cold_rebuilds_gt_60m"])
    rebuild_u = float(metrics["cold_rebuild_gt_60m_units"])
    ping_u = float(metrics["cold_gt_60m_ping_units"])
    p_ret = _finite_float(kw.get("return_prob_1h"))
    at_risk = kw.get("at_risk")
    returned = kw.get("returned")
    if p_ret is None and type(at_risk) is int and type(returned) is int and at_risk >= KEEPWARM_MIN_AT_RISK and 0 <= returned <= at_risk:
        p_ret = returned / float(at_risk + 10)
    daily_limit = _finite_float(kw.get("daily_limit_usd"))
    pings_7d = _nonneg_int(kw.get("pings_7d"))
    net_7d = _finite_float(kw.get("net_usd_7d"))
    proof_failed_7d = _nonneg_int(kw.get("proof_failed_7d"))
    cal_share_raw = _finite_float(kw.get("calibrated_rewrite_share"))
    rewrite_share = min(KEEPWARM_REWRITE_SHARE, max(0.0, cal_share_raw)) if cal_share_raw is not None else KEEPWARM_REWRITE_SHARE
    causal_replay_positive = kw.get("causal_replay_positive")

    base = {
        "cold_rebuilds_gt_60m": rebuilds,
        "cold_rebuild_tokens": int(metrics["cold_rebuild_gt_60m_tokens"]),
        "cold_rebuild_units": round(rebuild_u, 2),
        "estimated_ping_units": round(ping_u, 2),
        "return_prob_1h": p_ret,
        "auto_mutate": False,
    }

    if controls["runtime"] != "claude":
        return dict(base, action="not_applicable", reason="non_claude_runtime"), tripwires, actions
    if controls["main_ttl"] != "1h":
        return dict(base, action="stop", reason=f"main_ttl_is_{controls['main_ttl']}_not_1h"), tripwires, actions
    if proof_failed_7d > 0:
        tripwires.append("keepwarm_failed_cache_proof")
        actions.append("Keep-warm cache proof failed; inspect `measure.py keepwarm-decide status` before re-enabling.")
        return dict(base, action="stop", reason="failed_cache_proof_tripwire"), tripwires, actions
    if pings_7d >= KEEPWARM_TRIPWIRE_MIN_PINGS and net_7d is not None and net_7d < 0.0:
        tripwires.append("keepwarm_7d_negative_net")
        actions.append("Keep-warm 7-day net is negative; pause with `measure.py keepwarm-decide set off`.")
        return dict(base, action="stop", reason="negative_7d_net_tripwire"), tripwires, actions
    if daily_limit is not None and daily_limit <= 0.0:
        return dict(base, action="off", reason="daily_budget_zero"), tripwires, actions
    if rebuilds < 2 or ping_u <= 0.0:
        return dict(base, action="not_worth_it", reason="insufficient_large_cold_rebuilds"), tripwires, actions
    if type(at_risk) is int and at_risk < KEEPWARM_MIN_AT_RISK:
        return dict(base, action="abstain", reason="insufficient_return_history"), tripwires, actions
    if p_ret is None or p_ret <= 0.0:
        return dict(base, action="abstain", reason="unknown_return_probability"), tripwires, actions
    if causal_replay_positive is False:
        return dict(base, action="not_worth_it", reason="causal_replay_not_positive"), tripwires, actions

    avoided_full = rebuild_u * rewrite_share
    expected_avoided = p_ret * avoided_full
    lcb_ok = True
    if type(at_risk) is int and type(returned) is int and at_risk >= KEEPWARM_MIN_AT_RISK and 0 <= returned <= at_risk:
        lcb_ok = _wilson_lower_bound(returned, at_risk) * avoided_full >= KEEPWARM_LCB_BREAK_EVEN_MARGIN * ping_u
    if expected_avoided >= KEEPWARM_MARGIN * ping_u and expected_avoided > ping_u and lcb_ok:
        if not kw.get("enabled"):
            actions.append(
                f"Keep-warm clears 3x margin across {rebuilds} cold rebuilds; "
                "approve via `/token-optimizer:apply-safe` or `measure.py keepwarm-decide set on`."
            )
            return dict(base, action="advise_enable", reason="clears_3x_return_margin"), tripwires, actions
        return dict(base, action="keep_on", reason="enabled_and_net_positive"), tripwires, actions
    return dict(base, action="not_worth_it", reason="below_3x_return_margin"), tripwires, actions


def record_cache_stability_saving(
    db_path: Path,
    *,
    session_id: str,
    tokens_saved: int,
    cost_saved_usd: float,
    detail: str,
    model: str = "",
    dedup_key: str = "",
) -> dict[str, Any]:
    """Idempotently record a per-user `cache_prefix_stabilized` event in trends.db.

    Uses Token Optimizer's exact `savings_events` schema, redacts credentials before
    disk write, deduplicates on `(event_type, session_id, detail)` so retries are
    idempotent, and verifies the landed row via readback (`changes > 0`).
    Fails closed without raising when the DB path is missing, a symlink, or locked.
    """
    import sqlite3
    if (not session_id or not isinstance(tokens_saved, int) or isinstance(tokens_saved, bool)
            or tokens_saved <= 0 or not isinstance(cost_saved_usd, (int, float))
            or isinstance(cost_saved_usd, bool) or not math.isfinite(cost_saved_usd) or cost_saved_usd < 0.0):
        return {"recorded": False, "reason": "invalid_input", "changes": 0}
    try:
        path = Path(db_path)
        if path.is_symlink() or not path.parent.exists():
            return {"recorded": False, "reason": "invalid_db_path", "changes": 0}
        try:
            from credential_patterns import redact_credentials
            safe_detail = redact_credentials(str(detail or ""))
        except Exception:
            safe_detail = str(detail or "")
        if dedup_key:
            safe_detail = f"{safe_detail} [key:{dedup_key}]".strip()
        safe_detail = safe_detail[:400]
        ts = datetime.now(timezone.utc).isoformat()
        conn = sqlite3.connect(str(path), timeout=0.5)
        try:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS savings_events ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, timestamp TEXT NOT NULL, "
                "event_type TEXT NOT NULL, tokens_saved INTEGER NOT NULL DEFAULT 0, "
                "cost_saved_usd REAL NOT NULL DEFAULT 0.0, session_id TEXT, "
                "session_uuid TEXT, detail TEXT, model TEXT, unjoinable INTEGER DEFAULT 0)"
            )
            existing = conn.execute(
                "SELECT id FROM savings_events WHERE event_type = ? AND session_id = ? AND detail = ? LIMIT 1",
                (CACHE_STABILITY_EVENT_TYPE, session_id, safe_detail),
            ).fetchone()
            if existing is not None:
                return {"recorded": True, "idempotent_hit": True, "row_id": int(existing[0]), "changes": 0}
            cols = {row[1] for row in conn.execute("PRAGMA table_info(savings_events)")}
            if "model" in cols and "session_uuid" in cols:
                cur = conn.execute(
                    "INSERT INTO savings_events (timestamp, event_type, tokens_saved, cost_saved_usd, "
                    "session_id, session_uuid, detail, model) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (ts, CACHE_STABILITY_EVENT_TYPE, int(tokens_saved), float(cost_saved_usd),
                     session_id, session_id, safe_detail, str(model or "")),
                )
            else:
                cur = conn.execute(
                    "INSERT INTO savings_events (timestamp, event_type, tokens_saved, cost_saved_usd, "
                    "session_id, detail) VALUES (?, ?, ?, ?, ?, ?)",
                    (ts, CACHE_STABILITY_EVENT_TYPE, int(tokens_saved), float(cost_saved_usd),
                     session_id, safe_detail),
                )
            changes = int(cur.rowcount or 0)
            row_id = int(cur.lastrowid or 0)
            conn.commit()
            check = conn.execute(
                "SELECT id, tokens_saved FROM savings_events WHERE id = ? AND event_type = ?",
                (row_id, CACHE_STABILITY_EVENT_TYPE),
            ).fetchone()
            if changes <= 0 or check is None or int(check[1]) != int(tokens_saved):
                return {"recorded": False, "reason": "readback_failed", "changes": 0}
            return {"recorded": True, "idempotent_hit": False, "row_id": row_id, "changes": changes}
        finally:
            conn.close()
    except Exception:
        return {"recorded": False, "reason": "db_error", "changes": 0}


def decide_prestart_cohort_ttl(
    *,
    cohort: str,
    snapshot_dir: Path,
    controls: Optional[Mapping[str, Any]] = None,
    env: Optional[Mapping[str, str]] = None,
    config_path: Optional[Path] = None,
    user_settings_path: Optional[Path] = None,
    external_settings_paths: Sequence[Path] = (),
    billing_mode: str = "subscription",
    runtime: str = "claude",
) -> dict[str, Any]:
    """Decide 5m vs 1h BEFORE a session/segment starts behind the existing kill switch.

    Explicit overrides (`FORCE_PROMPT_CACHING_5M`, env vars, settings) always win.
    Defaults to 1h on cold start, uncertainty, or corrupt state; shuts off any cohort
    whose mature net savings go negative.
    """
    import cache_ttl_cohorts as _cohorts

    ctrl = (
        dict(controls) if controls is not None
        else resolve_ttl_controls(
            env=env,
            user_settings_path=user_settings_path,
            external_settings_paths=external_settings_paths,
            billing_mode=billing_mode,
            runtime=runtime,
        )
    )
    return _cohorts.decide_prestart_ttl(
        cohort=cohort,
        snapshot_dir=snapshot_dir,
        controls=ctrl,
        env=env,
        config_path=config_path,
    )


def evaluate_cache_ttl_policy(
    sessions_turns: Sequence[Mapping[str, Any]],
    *,
    controls: Optional[Mapping[str, Any]] = None,
    subagent_state: Optional[Mapping[str, Any]] = None,
    keepwarm_state: Optional[Mapping[str, Any]] = None,
    static_instability_findings: Sequence[Mapping[str, Any]] = (),
    cohort_snapshot_dir: Optional[Path] = None,
    cohort_config_path: Optional[Path] = None,
    cohort_env: Optional[Mapping[str, str]] = None,
    prestart_cohort: Optional[str] = None,
) -> dict[str, Any]:
    """Evaluate the unified cache-TTL & cache-break policy across existing approved controls.

    Never mutates settings, config, or transcripts. All cost comparisons are unrounded.
    """
    ctrl = dict(controls) if controls is not None else resolve_ttl_controls()
    main_metrics = _aggregate_session_metrics(sessions_turns, is_subagent_filter=False)
    sub_metrics = _aggregate_session_metrics(sessions_turns, is_subagent_filter=True)

    main_res, tw_main, act_main = _evaluate_main_lever(ctrl, main_metrics)
    sub_res, tw_sub, act_sub = _evaluate_subagent_lever(ctrl, sub_metrics, subagent_state)
    kw_res, tw_kw, act_kw = _evaluate_keepwarm_lever(ctrl, main_metrics, keepwarm_state)

    # Aggregate runtime within-TTL cache breaks across all Claude sessions
    default_ttl_s = TTL_5M_SECONDS if ctrl.get("main_ttl") == "5m" else TTL_1H_SECONDS
    total_breaks = total_rebuilt = total_msw = total_msw_tok = total_writes = 0
    total_waste_u = 0.0
    for sess in sessions_turns:
        if not isinstance(sess, Mapping) or str(sess.get("runtime") or "claude") != "claude":
            continue
        ttl_s = TTL_5M_SECONDS if bool(sess.get("is_subagent")) and ctrl.get("subagent_ttl") == "5m" else default_ttl_s
        br = detect_runtime_cache_breaks(sess.get("turns") or [], default_ttl_seconds=ttl_s)
        total_breaks += br["break_events"]
        total_rebuilt += br["rebuilt_tokens"]
        total_waste_u += br["wasted_reference_units"]
        total_msw += br["model_switch_events"]
        total_msw_tok += br["model_switch_rebuilt_tokens"]
        total_writes += br["total_write_tokens"]

    br_share = (total_rebuilt / float(total_writes)) if total_writes > 0 else 0.0
    br_tripped = (
        total_breaks >= CACHE_BREAK_TRIPWIRE_MIN_EVENTS
        or (total_rebuilt >= CACHE_BREAK_TRIPWIRE_MIN_TOKENS and br_share >= CACHE_BREAK_TRIPWIRE_MIN_WRITE_SHARE)
    )
    tw_br: list[str] = []
    act_br: list[str] = []
    static_count = sum(1 for f in static_instability_findings if isinstance(f, Mapping) and f.get("name") == "cache_instability")
    if br_tripped:
        tw_br.append("runtime_within_ttl_cache_breaks")
        cause_hint = (
            f"Correlated with {static_count} static prefix-instability finding(s) in CLAUDE.md / MCP / processes."
            if static_count else
            "Check CLAUDE.md headers, MCP server churn, and mid-session prompt/tool edits via `measure.py audit`."
        )
        act_br.append(
            f"Detected {total_breaks} within-TTL same-model cache break(s) rewriting {total_rebuilt:,} tokens "
            f"(~${total_waste_u / 1e6:,.2f} wasted). {cause_hint}"
        )

    break_res = {
        "break_events": total_breaks,
        "rebuilt_tokens": total_rebuilt,
        "wasted_reference_units": round(total_waste_u, 2),
        "model_switch_events": total_msw,
        "model_switch_rebuilt_tokens": total_msw_tok,
        "total_write_tokens": total_writes,
        "break_share_of_writes": round(br_share, 4),
        "static_instability_findings": static_count,
        "tripwire_tripped": br_tripped,
        "action": "advise_stabilize_prefix" if br_tripped else "healthy",
        "auto_mutate": False,
    }

    tw_coh: list[str] = []
    act_coh: list[str] = []
    levers: dict[str, Any] = {
        "main_session_ttl": main_res,
        "subagent_ttl": sub_res,
        "keepwarm": kw_res,
        "cache_break_prevention": break_res,
    }
    if cohort_snapshot_dir is not None:
        import cache_ttl_cohorts as _cohorts
        coh_summary = _cohorts.summarize_cohorts(cohort_snapshot_dir)
        ks_enabled = _cohorts.is_kill_switch_enabled(env=cohort_env, config_path=cohort_config_path)
        for shut_c in coh_summary["shutoff_cohorts"]:
            tw_coh.append(f"cohort_ttl_shutoff:{shut_c}")
            act_coh.append(
                f"Cohort cache-TTL shutoff active for '{shut_c}' (mature 5m net went negative); defaulting to 1h."
            )
        coh_lever: dict[str, Any] = {
            "kill_switch_enabled": ks_enabled,
            "cohorts": coh_summary["cohorts"],
            "shutoff_cohorts": coh_summary["shutoff_cohorts"],
            "pending_count": coh_summary["pending_count"],
            "generation": coh_summary["generation"],
            "auto_mutate": False,
        }
        if prestart_cohort is not None:
            coh_lever["prestart_decision"] = _cohorts.decide_prestart_ttl(
                cohort=prestart_cohort,
                snapshot_dir=cohort_snapshot_dir,
                controls=ctrl,
                env=cohort_env,
                config_path=cohort_config_path,
            )
        levers["cohort_ttl"] = coh_lever

    tripwires = tw_main + tw_sub + tw_kw + tw_br + tw_coh
    actions = act_main + act_sub + act_kw + act_br + act_coh
    verdict = "tripwire_alert" if tripwires else ("actionable_advice" if actions else "keep_current")
    return {
        "schema_version": 1,
        "read_only": True,
        "mutated_files": [],
        "controls": ctrl,
        "levers": levers,
        "tripwires_active": tripwires,
        "recommended_actions": actions,
        "policy_verdict": verdict,
    }


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only cache-TTL & cache-break policy inspector.")
    parser.add_argument("--settings", type=Path, default=None, help="Optional Claude user settings.json path.")
    parser.add_argument("--billing", choices=("subscription", "api"), default="subscription")
    parser.add_argument("--runtime", default="claude")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    ctrl = resolve_ttl_controls(user_settings_path=args.settings, billing_mode=args.billing, runtime=args.runtime)
    result = evaluate_cache_ttl_policy([], controls=ctrl)
    if args.json:
        sys.stdout.write(json.dumps(result, indent=2, sort_keys=True) + "\n")
    else:
        sys.stdout.write(
            f"Cache TTL Policy (read-only): verdict={result['policy_verdict']}, "
            f"main={ctrl['main_ttl']} ({ctrl['main_source']}), "
            f"subagent={ctrl['subagent_ttl']} ({ctrl['subagent_source']})\n"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
