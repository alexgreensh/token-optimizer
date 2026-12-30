"""Limit-unit accounting: one currency for savings and plan limits (SPEC-limit-units).

Prices every token class in input-equivalent limit units using the exact model card
ratios (R9), never a hard-coded 0.1 read factor. Unknown models stay unpriced (R10).
Also handles expand_round_trip debits, per-feature signed net, and transcript
row deduplication / row-timestamp windowing.
"""
from __future__ import annotations

import bisect
import hashlib
import json
import math
import os
import re
import sqlite3
import time
from datetime import datetime
from pathlib import Path

from . import own_price_card

LIMIT_UNITS_LABEL = "share of window, modeled at API-rate weights"


def net_positive_debit(by_category, debit_key, credit_key):
    debit = by_category.pop(debit_key, None)
    if not debit:
        return 0, 0.0, 0
    d_tok = int(debit.get("tokens_saved", 0) or 0)
    d_cost = float(debit.get("cost_saved_usd", 0.0) or 0.0)
    d_events = int(debit.get("events", 0) or 0)
    credit = by_category.setdefault(credit_key, {"events": 0, "tokens_saved": 0, "cost_saved_usd": 0.0})
    credit["tokens_saved"] = int(credit.get("tokens_saved", 0) or 0) - d_tok
    credit["cost_saved_usd"] = round(float(credit.get("cost_saved_usd", 0.0) or 0.0) - d_cost, 4)
    return -2 * d_tok, -2 * d_cost, -d_events


def net_delta_reread_compression(by_feature):
    out = {feature: dict(data) for feature, data in (by_feature or {}).items()}
    debit = out.pop("delta_read_reread", None)
    if not debit:
        return out
    target = out.setdefault("delta_read", {
        "events": 0, "original_tokens": 0, "compressed_tokens": 0,
        "tokens_saved": 0, "cost_saved_usd": 0.0,
    })
    for key in ("original_tokens", "compressed_tokens", "tokens_saved",
                "unpriced_credit_tokens", "unpriced_debit_tokens", "unpriced_tokens"):
        target[key] = int(target.get(key, 0) or 0) + int(debit.get(key, 0) or 0)
    target["cost_saved_usd"] = round(
        float(target.get("cost_saved_usd", 0.0) or 0.0)
        + float(debit.get("cost_saved_usd", 0.0) or 0.0), 6)
    return out


def net_delta_reread_tokens(rows):
    out = dict(rows or {})
    debit = int(out.pop("delta_read_reread", 0) or 0)
    if debit:
        out["delta_read"] = int(out.get("delta_read", 0) or 0) + debit
    return out


def _resolve_card(facade, model, tier=None, per_request=False, full_input=0, as_of=None):
    """Return the exact rate card dict for *model*, or None if unknown (R9/R10).

    `as_of` is the moment a past request ran; without it the current card applies."""
    if not model:
        return None
    if tier is None:
        tier = facade._load_pricing_tier()
    tier_data = facade.PRICING_TIERS.get(tier, facade.PRICING_TIERS["anthropic"])
    for norm_fn, pricing, lc_pricing, lc_threshold in (
        (facade._normalize_openai_model_name, facade.OPENAI_MODEL_PRICING,
         facade.OPENAI_LONG_CONTEXT_PRICING, facade.OPENAI_LONG_CONTEXT_INPUT_THRESHOLD),
        (facade._normalize_gemini_model_name, facade.GEMINI_MODEL_PRICING,
         facade.GEMINI_LONG_CONTEXT_PRICING, facade.GEMINI_LONG_CONTEXT_INPUT_THRESHOLD),
    ):
        key = norm_fn(model)
        if key:
            long = bool(per_request and full_input > lc_threshold and key in lc_pricing)
            rates = lc_pricing[key] if long else pricing[key]
            if as_of is not None:
                from . import dated_cards
                rates = dated_cards.card_on(facade, key, rates, as_of, long)
            return rates
    normalized = facade._claude_price_key(model, tier_data["claude_models"])
    if normalized and normalized in tier_data["claude_models"]:
        rates = tier_data["claude_models"][normalized]
        lc_models = tier_data.get("claude_models_lc") or {}
    else:
        rates = facade.PRICING_TIERS["anthropic"]["claude_models"].get(normalized or "")
        lc_models = facade.PRICING_TIERS["anthropic"].get("claude_models_lc") or {}
        if rates is None:
            return None
    if (per_request and normalized in lc_models
            and full_input > facade.ANTHROPIC_LONG_CONTEXT_INPUT_THRESHOLD):
        rates = lc_models[normalized]
    return rates


def model_card_ratios(facade, model, tier=None, per_request=False, full_input=0, as_of=None):
    """Return input-normalized class multipliers from the exact model card, or None."""
    rates = _resolve_card(facade, model, tier=tier, per_request=per_request, full_input=full_input, as_of=as_of)
    if not rates:
        return None
    inp = float(rates.get("input") or 0.0)
    if inp <= 0.0:
        return None
    cw5 = float(rates.get("cache_write", inp * 1.25))
    cw1 = float(rates.get("cache_write_1h", inp * 2.0))
    cr = float(rates.get("cache_read", 0.0))
    out = float(rates.get("output", 0.0))
    return {
        "input": 1.0,
        "cache_write_5m": cw5 / inp,
        "cache_write_1h": cw1 / inp,
        "cache_read": cr / inp,
        "output": out / inp,
        "input_rate_per_m": inp,
        "cache_read_rate_per_m": cr,
    }


def limit_units(row, facade=None, tier=None, per_request=False):
    """Compute input-equivalent limit units for a usage or savings row.

    Formula:
      input*1 + cache_write_5m*1.25 + cache_write_1h*2
      + cache_read*(card read ratio) + output*(card output ratio)
    where 5m/1h write ratios default to 1.25 / 2.0 (or card ratios when set)
    and read/output ratios always come from the exact model card (R9).
    Unknown model cards return priced=False, units=0.0, unpriced_tokens>0 (R10).
    """
    if facade is None:
        from . import _compat
        facade = _compat.facade()
    r = row or {}
    model = r.get("model") or ""
    inp = int(r.get("input", r.get("fresh_input", r.get("input_tokens", 0))) or 0)
    out = int(r.get("output", r.get("output_tokens", 0)) or 0)
    cr = int(r.get("cache_read", r.get("cache_read_input_tokens", 0)) or 0)
    cw1 = r.get("cache_write_1h", r.get("cache_create_1h"))
    cw5 = r.get("cache_write_5m", r.get("cache_create_5m"))
    cw_total = int(r.get("cache_write", r.get("cache_create", r.get("cache_creation_input_tokens", 0))) or 0)
    if cw1 is not None or cw5 is not None:
        w1 = int(cw1 or 0)
        w5 = int(cw5 or 0)
        if cw_total and (w1 + w5 == 0 or cw_total * (w1 + w5) > 0):
            if abs(cw_total) > abs(w1 + w5):
                w5 += cw_total - w1 - w5
    else:
        w1 = 0
        w5 = cw_total
    full_input = inp + cr + w5 + w1
    ratios = model_card_ratios(facade, model, tier=tier, per_request=per_request, full_input=full_input)
    if ratios is None:
        return {
            "units": 0.0,
            "priced": False,
            "unpriced_tokens": abs(inp) + abs(out) + abs(cr) + abs(w5) + abs(w1),
            "model": model,
            "by_class": {"input": 0.0, "cache_write_5m": 0.0, "cache_write_1h": 0.0,
                         "cache_read": 0.0, "output": 0.0},
        }
    by_class = {
        "input": float(inp) * 1.0,
        "cache_write_5m": float(w5) * ratios["cache_write_5m"],
        "cache_write_1h": float(w1) * ratios["cache_write_1h"],
        "cache_read": float(cr) * ratios["cache_read"],
        "output": float(out) * ratios["output"],
    }
    return {
        "units": sum(by_class.values()),
        "priced": True,
        "unpriced_tokens": 0,
        "model": model,
        "by_class": by_class,
        "ratios": ratios,
    }


def log_expand_round_trip(facade, session_id, tool_use_id, feature="tool_archive",
                          expand_ts=None, next_request=None):
    """Record a pending occurrence. Its causal request usually does not exist yet."""
    detail = f"{tool_use_id} ({feature})"
    unknown = {"logged": False, "round_trip_unknown": True, "tokens": 0, "cost_usd": None}
    if next_request is None:
        if expand_ts:
            detail += " after=" + str(expand_ts)
        facade._log_savings_event("expand_round_trip", 0, session_id=session_id,
                                  detail=detail + " round_trip_unknown", cost_per_mtok=0)
        return unknown
    count, model = next_request
    rates = model_card_ratios(facade, model, as_of=expand_ts or time.time())
    rate = rates["cache_read_rate_per_m"] if rates else None
    facade._log_savings_event("expand_round_trip", count, session_id=session_id, model=model,
                              detail=detail + (" cache" if rates or not count else " unpriced"),
                              cost_per_mtok=rate or 0)
    return {"logged": True, "round_trip_unknown": rate is None and bool(count), "tokens": count,
            "cost_usd": round(count * rate / 1e6, 6) if rate is not None else None, "model": model}


def delivery(facade, session, key, text, tool=None, ranges=None):
    """Keep the archive range ledger for attribution. Charge overlaps as delivery only."""
    from visibility_rule import valid_session
    sid = session if valid_session(session) else None
    name = re.sub(r"[^A-Za-z0-9_.:-]", "", str(tool or ""))[:120]
    feature = {"Grep": "builtin_grep", "Glob": "builtin_glob",
               "Bash": "bash_compress_pipeline"}.get(name, "tool_archive")
    try:
        length = len(text)
        spans = [(0, length)] if ranges is None else ranges
        wanted = [(max(0, a), min(length, b)) for a, b in spans if min(length, b) > max(0, a)]
        payload = facade._estimate_tokens("".join(text[a:b] for a, b in wanted))
        covered = []
        if payload and facade.TRENDS_DB.exists():
            conn = facade._init_trends_db()
            try:
                rows = conn.execute(
                    "SELECT detail FROM savings_events WHERE event_type='tool_archive_reexpand' "
                    "AND session_id IS ? AND (detail=? OR substr(detail,1,?)=?)",
                    (sid, key, len(key) + 1, key + " "))
                for (detail,) in rows:
                    prior = facade._reexpand_detail_ranges(detail, length)
                    if prior is None:
                        covered = [(0, length)]
                        break
                    covered.extend(prior)
            finally:
                conn.close()
        fresh = facade._subtract_char_ranges(wanted, covered)
        tokens = facade._estimate_tokens("".join(text[a:b] for a, b in fresh)) if fresh else 0
        if tokens:
            detail = f"{key} ({name})" if name else key
            if ranges is not None or fresh != wanted:
                detail += " chars " + ",".join(f"{a}-{b}" for a, b in fresh)
            facade._log_savings_event("tool_archive_reexpand", tokens, session_id=sid, detail=detail)
        if payload > tokens:
            facade._log_savings_event("expand_round_trip", payload - tokens, session_id=sid,
                                      detail=f"{key} ({feature}) repeat")
        log_expand_round_trip(facade, sid, key, feature)
    except (OSError, TypeError, ValueError, sqlite3.Error):
        # Accounting must never prevent delivery of the archived result.
        return


def _epoch(stamp):
    try:
        if isinstance(stamp, (float, int)) or str(stamp).replace(".", "", 1).isdigit():
            return float(stamp)
        return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
    except (AttributeError, ValueError, OverflowError, OSError):
        return None


def _requests(paths):
    """Deduplicate streaming chunks and resumed copies before applying the time boundary.

    [(first time, id, cache read tokens, model, (fetches, other tool calls))]
    """
    seen = {}
    for path in paths:
        try:
            if not Path(path).is_file():
                continue
            with open(path, encoding="utf-8", errors="replace") as lines:
                for line in lines:
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(row, dict) or row.get("type") not in (None, "assistant"):
                        continue
                    msg = row.get("message") or {}
                    if not isinstance(msg, dict):
                        continue
                    key = row.get("requestId") or msg.get("id")
                    ts = _epoch(row.get("timestamp"))
                    if not isinstance(key, str) or ts is None:
                        continue
                    usage = msg.get("usage") or row.get("usage")
                    entry = seen.setdefault(key, [ts, None, "", {}])
                    entry[0] = min(entry[0], ts)
                    for block in msg.get("content") if isinstance(msg.get("content"), list) else []:
                        if isinstance(block, dict) and block.get("type") == "tool_use":
                            entry[3][str(block.get("id"))] = _is_fetch(block)
                    if not isinstance(usage, dict):
                        continue
                    model = msg.get("model") or row.get("model")
                    if isinstance(model, str) and model:
                        entry[2] = model
                    count = usage.get("cache_read_input_tokens", usage.get("cache_read"))
                    if isinstance(count, int) and count >= 0:
                        entry[1] = max(entry[1] or 0, count)
        except OSError:
            continue
    return sorted(((ts, key, count, model, (sum(tools.values()), len(tools) - sum(tools.values())))
                   for key, (ts, count, model, tools) in seen.items()), key=lambda request: request[:2])


def _is_fetch(block):
    """A tool call that brings an archived result back: measure.py expand, or a tool of that name."""
    command = block.get("input").get("command") if isinstance(block.get("input"), dict) else ""
    return "expand" in str(block.get("name")).lower() or bool(re.search(r"\bexpand\b", str(command or "")))


def _was_coming_anyway(requests, i, denial):
    """Another tool call went out beside the fetch, so its next request is not ours to pay."""
    if not i:
        return False
    fetches, others = requests[i - 1][4]
    return fetches + others > 1 if denial else bool(fetches and others)


def reconcile(facade, conn):
    """Resolve pending rows in place only after ingestion. A shared request is paid once."""
    if os.environ.get("TOKEN_OPTIMIZER_HOOK_STARTED_WALL") or conn.in_transaction:
        return
    from . import refetch_credit
    refetch_credit.drain(conn)
    pending = {}
    for row in conn.execute(
            "SELECT id, COALESCE(session_uuid,session_id), timestamp, detail, event_type FROM savings_events "
            "WHERE (event_type='expand_round_trip' AND detail LIKE '% round_trip_unknown') "
            "OR (event_type='refetch_denial' AND detail LIKE '% unpriced') ORDER BY id"):
        pending.setdefault(row[1], []).append(row)
    if not pending:
        return
    updates, reasons, shared = [], [], []
    for session, rows in pending.items():
        paths = [p for (p,) in conn.execute("SELECT DISTINCT jsonl_path FROM session_log "
                                            "WHERE session_uuid=? AND jsonl_path IS NOT NULL", (session,))]
        requests = _requests(paths)
        times = [r[0] for r in requests]
        for event_id, _, timestamp, detail, kind in rows:
            start = _epoch(detail.split(" after=")[1].split()[0] if " after=" in detail else timestamp)
            if start is None:
                continue
            i = bisect.bisect_right(times, start)
            if i == len(times):
                continue
            stamp, request, count, model, _tools = requests[i]
            rates = model_card_ratios(facade, model, as_of=stamp)
            if kind == "refetch_denial":
                if rates:
                    reasons.append((rates["input_rate_per_m"], model, detail[:-9], event_id, detail))
                continue
            if _was_coming_anyway(requests, i, "(refetch_denial)" in detail):
                shared.append((detail.rsplit(" round_trip_unknown", 1)[0] + " no extra request", event_id, detail))
                continue
            if count is None:
                continue
            rate = rates["cache_read_rate_per_m"] if rates else None
            tag = hashlib.sha256(request.encode()).hexdigest()
            updates.append((event_id, detail, tag, model, count, rate))
    if not updates and not reasons and not shared:
        return
    # Acquire the lock only after reading transcripts. Recheck the pending marker
    # inside the transaction so a concurrent refresh cannot book a second charge.
    with conn:
        conn.executemany("UPDATE savings_events SET cost_saved_usd=tokens_saved*?/1000000.0, model=?, detail=? "
                         "WHERE id=? AND detail=?", reasons)
        conn.executemany("UPDATE savings_events SET detail=? WHERE id=? AND detail=?", shared)
        for event_id, detail, tag, model, count, rate in updates:
            suffix = " request=" + tag
            base = detail.rsplit(" round_trip_unknown", 1)[0]
            conn.execute(
                "UPDATE savings_events SET tokens_saved=?, cost_saved_usd=?, model=?, detail=? "
                "WHERE id=? AND detail=? AND NOT EXISTS (SELECT 1 FROM savings_events "
                "WHERE event_type='expand_round_trip' AND detail LIKE ?)",
                (count, count * (rate or 0) / 1e6, model,
                 base + (" unpriced" if rate is None and count else " cache") + suffix,
                 event_id, detail, "%" + suffix))
            conn.execute("UPDATE savings_events SET detail=? WHERE id=? AND detail=?",
                         (base + " shared" + suffix, event_id, detail))


def reconcile_pending(facade, conn):
    if not isinstance(conn, sqlite3.Connection) or os.environ.get("TOKEN_OPTIMIZER_HOOK_STARTED_WALL"):
        return
    import archive_verify
    try:
        reconcile(facade, conn)
    except (sqlite3.Error, OSError, ValueError):
        pass  # An old or read-only store keeps the pending markers.
    from . import archive_proof, lean_resume_receivers, price_catchup
    try:
        archive_proof.for_report(conn)
    except (sqlite3.Error, OSError, ValueError):
        pass  # They stay open, and the totals say so.
    try:
        price_catchup.for_report(facade, conn)
    except (sqlite3.Error, OSError, ValueError):
        pass  # So do these.
    try:
        lean_resume_receivers.for_report(facade, conn)
    except (sqlite3.Error, OSError, ValueError):
        pass  # And these.
    archive_verify.reconcile(conn)
    import compression_verify
    compression_verify.reconcile(conn)


def open_archives(conn, cutoff):
    from . import _compat, archive_proof, lean_resume_receivers, price_catchup
    return max(archive_proof.open_sessions(conn, cutoff), price_catchup.open_sessions(_compat.facade(), conn, cutoff),
               lean_resume_receivers.open_sessions(conn, cutoff))


def trip_rows(conn, table, cutoff):
    return conn.execute("SELECT detail, tokens_saved, cost_saved_usd FROM " + table +
                        " WHERE event_type='expand_round_trip' AND timestamp>=?", (cutoff,)).fetchall()


def apply_round_trip_and_feature_net(summary, counted=None, labels=None, conn=None, cutoff=None, trips=None):
    """Pop expand_round_trip bookkeeping from by_category and attach per-feature net.

    net = first_write + repeat_reads - reexpand - round_trip (signed, no floor at 0).
    """
    if not isinstance(summary, dict):
        return summary
    by_cat = summary.get("by_category")
    if not isinstance(by_cat, dict):
        by_cat = {}
        summary["by_category"] = by_cat
    labels = labels or {}

    rt_entry = by_cat.pop("expand_round_trip", None)
    rt_unknown = 0
    rt_by_feature = {}
    if trips is None and conn is not None and cutoff is not None:
        trips = trip_rows(conn, "savings_events", cutoff)
    cache_tokens = unpriced = 0
    if trips is not None:
        for detail, tok, cost in trips:
            d = str(detail or "")
            if "round_trip_unknown" in d or " unpriced" in d:
                rt_unknown += 1
            if " unpriced" in d:
                unpriced += int(tok or 0)
            if " cache" in d or " unpriced" in d:
                cache_tokens += int(tok or 0)
            if not tok:
                continue
            feat = d.partition("(")[2].partition(")")[0].strip() or "tool_archive"
            slot = rt_by_feature.setdefault(feat, [0, 0.0])
            slot[0] += int(tok)
            slot[1] += float(cost or 0.0)
    elif rt_entry:
        rt_tok = int(rt_entry.get("tokens_saved") or 0)
        rt_cost = float(rt_entry.get("cost_saved_usd") or 0.0)
        if rt_tok > 0:
            rt_by_feature["tool_archive"] = [rt_tok, rt_cost]
        else:
            rt_unknown += int(rt_entry.get("events") or 0)

    if rt_entry:
        rt_tok = int(rt_entry.get("tokens_saved") or 0)
        rt_cost = float(rt_entry.get("cost_saved_usd") or 0.0)
        rt_ev = int(rt_entry.get("events") or 0)
        summary["total_tokens"] = int(summary.get("total_tokens") or 0) - 2 * rt_tok
        summary["total_cost_usd"] = round(float(summary.get("total_cost_usd") or 0.0) - 2 * rt_cost, 4)
        summary["total_events"] = max(0, int(summary.get("total_events") or 0) - rt_ev)

    reread_by_cat = {}
    if isinstance(counted, dict):
        for k, v in (counted.get("by_category") or {}).items():
            if isinstance(v, dict):
                reread_by_cat[k] = (
                    int(v.get("reread_tokens") or 0),
                    float(v.get("reread_usd") or 0.0),
                )

    feature_net = {}
    all_keys = list(by_cat.keys()) + [k for k in rt_by_feature if k not in by_cat]
    for feat in all_keys:
        entry = by_cat.get(feat) or {}
        fw_tok = int(entry.get("tokens_saved") or 0)
        fw_usd = float(entry.get("cost_saved_usd") or 0.0)
        rr_tok, rr_usd = reread_by_cat.get(feat, (0, 0.0))
        rt_tok, rt_usd = rt_by_feature.get(feat, (0, 0.0))
        if rt_tok:
            entry = by_cat.setdefault(feat, {"events": 0, "recovery_only": True})
            entry["tokens_saved"] = fw_tok - rt_tok
            entry["cost_saved_usd"] = round(fw_usd - rt_usd, 4)
        net_tok = fw_tok + rr_tok - rt_tok
        net_usd = round(fw_usd + rr_usd - rt_usd, 4)
        feature_net[feat] = {
            "label": labels.get(feat, feat.replace("_", " ").title()),
            "first_write_tokens": fw_tok,
            "repeat_read_tokens": rr_tok,
            "round_trip_tokens": rt_tok,
            "net_tokens": net_tok,
            "first_write_usd": round(fw_usd, 4),
            "repeat_read_usd": round(rr_usd, 4),
            "round_trip_usd": round(rt_usd, 4),
            "net_usd": net_usd,
        }
    summary["feature_net"] = feature_net
    summary["round_trip_unknown"] = rt_unknown
    summary["round_trip_cache_tokens"] = cache_tokens
    summary["round_trip_unpriced_tokens"] = unpriced
    summary["expand_round_trip_tokens"] = sum(v[0] for v in rt_by_feature.values())
    summary["expand_round_trip_usd"] = round(sum(v[1] for v in rt_by_feature.values()), 4)
    return summary


def plan_limits_summary(facade, conn, days, summary=None, counted=None, default_model=None):
    """Compute plan-limits share in limit units using limit_units() for both sides.

    Denominator: all top-level requests in the window in limit_units().
    Numerator: measured savings (first write + repeat reads - re-expand - round trip)
    converted through the same limit_units() function.
    Keeps old fresh+output denominator in diagnostic_fresh_plus_output_tokens.
    """
    cutoff = (facade.datetime.now() - facade.timedelta(days=days)).date().isoformat()
    today = facade.datetime.now().date().isoformat()
    columns = {row[1] for row in conn.execute("PRAGMA table_info(session_log)")}
    parent = "parent_daily_usage_json" if "parent_daily_usage_json" in columns else "daily_usage_json"
    side = "COALESCE(is_sidechain,0)=0" if "is_sidechain" in columns else "1=1"

    denom_units = 0.0
    unpriced_tokens = 0
    diag_fresh_out = 0
    by_class = {"input": 0.0, "cache_write_5m": 0.0, "cache_write_1h": 0.0,
                "cache_read": 0.0, "output": 0.0}
    model_weights = {}

    for (raw,) in conn.execute(f"SELECT {parent} FROM session_log WHERE {side} " + own_price_card.own_rows_sql(facade)):
        try:
            daily = json.loads(raw or "{}")
        except (TypeError, ValueError):
            continue
        if not isinstance(daily, dict):
            continue
        for day, models in daily.items():
            if not (isinstance(day, str) and cutoff <= day <= today and isinstance(models, dict)):
                continue
            for model, usage in models.items():
                if not isinstance(usage, dict):
                    continue
                diag_fresh_out += int(usage.get("fresh_input") or 0) + int(usage.get("output") or 0)
                lu = limit_units({"model": model, **usage}, facade=facade)
                if lu["priced"]:
                    denom_units += lu["units"]
                    model_weights[model] = model_weights.get(model, 0.0) + lu["units"]
                    for k in by_class:
                        by_class[k] += lu["by_class"][k]
                else:
                    unpriced_tokens += lu["unpriced_tokens"]

    # Pick dominant priced model in the window for converting aggregate saved tokens
    ref_model = default_model
    if not ref_model and model_weights:
        ref_model = max(model_weights.items(), key=lambda kv: kv[1])[0]

    saved_units = 0.0
    if summary and ref_model:
        overhead = (summary.get("session_effect") or {}).get("overhead") or {}
        cache_cost = int(summary.get("round_trip_cache_tokens") or 0)
        fw_tok = int(summary.get("total_tokens") or 0) + cache_cost - int(overhead.get("injected_tokens") or 0)
        rr_tok = int((counted or {}).get("reread_tokens") or 0) - cache_cost - int(overhead.get("reread_tokens") or 0)
        # First-write removals save cache_write (5m conservative) or input;
        # repeat reads save cache_read. Both go through limit_units().
        saved_row = {
            "model": ref_model,
            "input": 0,
            "cache_write_5m": fw_tok,
            "cache_read": rr_tok,
            "output": 0,
        }
        saved_lu = limit_units(saved_row, facade=facade)
        if saved_lu["priced"]:
            saved_units = saved_lu["units"]

    # Earlier compaction is signed and already net of its own request cost.
    # Convert each priced event with its own model rather than the window model.
    unpriced_estimate_events = 0
    if summary and summary.get("autocompact_window_estimated"):
        table = facade._counted_table(conn, "savings_events")
        for (detail,) in conn.execute(
            f"SELECT detail FROM {table} WHERE event_type=? AND timestamp >= ?",
            ("autocompact_window_estimated", cutoff),
        ):
            try:
                units = float(json.loads(detail)["net_limit_units"])
                if not math.isfinite(units):
                    raise ValueError("invalid units")
            except (TypeError, ValueError, AttributeError):
                unpriced_estimate_events += 1
                continue
            except KeyError:
                unpriced_estimate_events += 1
                continue
            saved_units += units

    share_pct = round(saved_units / denom_units * 100.0, 4) if denom_units > 0 else None
    from . import cold_guard
    guard = (summary or {}).get(cold_guard.ESTIMATE_KEY)
    if guard is None:
        guard = cold_guard.estimate(facade, days=days)
    estimated = {}
    units = guard.get("limit_units_saved")
    if guard.get("events") and units is not None:
        estimated[cold_guard.ESTIMATE_KEY] = {
            "label": guard["label"], "saved_units": units,
            "share_pct": round(units / denom_units * 100.0, 4) if denom_units > 0 else None,
        }
    return {
        "label": LIMIT_UNITS_LABEL,
        "share_pct": share_pct,
        "saved_units": round(saved_units, 2),
        "denominator_units": round(denom_units, 2),
        "unpriced_tokens": unpriced_tokens,
        "unpriced_estimate_events": unpriced_estimate_events,
        "diagnostic_fresh_plus_output_tokens": diag_fresh_out,
        "by_class": {k: round(v, 2) for k, v in by_class.items()},
        "reference_model": ref_model,
        "estimated_by_feature": estimated,
    }


def dedupe_transcript_rows(rows, cutoff_iso=None, end_iso=None):
    """Deduplicate assistant rows by message id and tool results by tool_use_id
    across files, filtering strictly by each row's own timestamp (R6).
    """
    seen_msg_ids = set()
    seen_tool_ids = set()
    kept = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        ts = row.get("timestamp") or ""
        if cutoff_iso and (not ts or ts < cutoff_iso):
            continue
        if end_iso and ts and ts > end_iso:
            continue
        msg = row.get("message") if isinstance(row.get("message"), dict) else {}
        role = msg.get("role") or row.get("type") or ""
        if role == "assistant" or msg.get("id") or row.get("requestId"):
            mid = msg.get("id") or row.get("requestId")
            if mid:
                if mid in seen_msg_ids:
                    continue
                seen_msg_ids.add(mid)
            kept.append(row)
            continue
        # Tool result rows: dedupe by tool_use_id across files
        content = msg.get("content") if isinstance(msg.get("content"), list) else []
        tids = [b.get("tool_use_id") for b in content
                if isinstance(b, dict) and b.get("type") == "tool_result" and b.get("tool_use_id")]
        if not tids and row.get("tool_use_id"):
            tids = [row["tool_use_id"]]
        if tids:
            if all(t in seen_tool_ids for t in tids):
                continue
            seen_tool_ids.update(tids)
        kept.append(row)
    return kept
