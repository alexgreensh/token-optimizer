"""Billing, context attribution, span-union ownership, and persistence valuation
for scripts/oracle_workload.py.

Reuses rate cards from skills/token-optimizer/pricing/prices.json and rebuild
detection from skills/token-optimizer/scripts/_measure/counted_position.py.
Pure aggregate computation only; never emits transcript text or paths.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
import json
import math
from pathlib import Path
import re
import runpy
import statistics
import sys
from typing import Any, Optional

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SCRIPTS_DIR = Path(__file__).resolve().parent
_OPT_SCRIPTS_DIR = _REPO_ROOT / "skills" / "token-optimizer" / "scripts"
_PRICES_PATH = _REPO_ROOT / "skills" / "token-optimizer" / "pricing" / "prices.json"

try:
    from scripts import bench_replay as _replay
    from scripts import oracle_workload_parse as _parse
except ImportError:
    if str(_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(_SCRIPTS_DIR))
    import bench_replay as _replay
    import oracle_workload_parse as _parse

_COUNTED_POS = runpy.run_path(str(_OPT_SCRIPTS_DIR / "_measure" / "counted_position.py"))
_is_rebuild = _COUNTED_POS["is_rebuild"]

REF_MULTIPLIERS = {
    "fresh_input": 1.0,
    "cache_write_5m": 1.25,
    "cache_write_1h": 2.0,
    "cache_read": 0.1,
    "output": 5.0,
}

_REF_CARD = {
    "input": 1.0,
    "cache_write": 1.25,
    "cache_write_1h": 2.0,
    "cache_read": 0.1,
    "output": 5.0,
}

CONTEXT_SIZE_BUCKETS = (
    ("0_to_50k", 0, 50000),
    ("50k_to_150k", 50000, 150000),
    ("150k_to_250k", 150000, 250000),
    ("250k_to_500k", 250000, 500000),
    ("500k_plus", 500000, None),
)

ATTR_BUCKETS = ("prefix", "injections", "user", "assistant_text", "tool_calls", "tool_results", "unattributed")

_PRICES_CACHE: Optional[dict[str, Any]] = None


def _load_prices() -> dict[str, Any]:
    global _PRICES_CACHE
    if _PRICES_CACHE is None:
        try:
            _PRICES_CACHE = json.loads(_PRICES_PATH.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            _PRICES_CACHE = {}
    return _PRICES_CACHE


def _claude_card_key(model: str, claude_models: dict[str, Any]) -> Optional[str]:
    low = (model or "").strip().lower()
    if not low:
        return None
    if low in claude_models:
        return low
    # Strip date suffixes like -20251001 or -latest and normalize separators
    m = re.search(r"(opus|sonnet|haiku|fable|mythos)[-_ ]?(\d+)(?:[-_.](\d+))?", low)
    if m:
        fam, maj, mn = m.group(1), m.group(2), m.group(3)
        cands = [f"{fam}_{maj}_{mn}", f"{fam}_{maj}", fam] if mn else [f"{fam}_{maj}", fam]
        for cand in cands:
            if cand in claude_models:
                return cand
    for fam in ("opus", "sonnet", "haiku", "fable", "mythos"):
        if fam in low and fam in claude_models:
            return fam
    return None


def _lookup_named_card(model: str, table: dict[str, Any]) -> Optional[str]:
    low = (model or "").strip().lower()
    if not low:
        return None
    if low in table:
        return low
    # Strip trailing date suffix (-YYYY-MM-DD or -YYYYMMDD)
    stripped = re.sub(r"-\d{4}-\d{2}-\d{2}$|-\d{8}$", "", low)
    if stripped in table:
        return stripped
    return None


def resolve_model_card(model: str, full_input: int = 0) -> Optional[dict[str, float]]:
    """Resolve exact per-request rate card from prices.json, or None if unknown."""
    if not model or not isinstance(model, str):
        return None
    data = _load_prices()
    if not data:
        return None
    thresholds = data.get("thresholds") or {}

    openai_tbl = data.get("openai") or {}
    okey = _lookup_named_card(model, openai_tbl)
    if okey:
        lc = data.get("openai_long_context") or {}
        if full_input > int(thresholds.get("openai_long_context_input", 272000)) and okey in lc:
            return lc[okey]
        return openai_tbl[okey]

    gem_tbl = data.get("gemini") or {}
    gkey = _lookup_named_card(model, gem_tbl)
    if gkey:
        lc = data.get("gemini_long_context") or {}
        if full_input > int(thresholds.get("gemini_long_context_input", 200000)) and gkey in lc:
            return lc[gkey]
        return gem_tbl[gkey]

    anth_tbl = data.get("anthropic") or {}
    ckey = _claude_card_key(model, anth_tbl)
    if ckey:
        lc = data.get("anthropic_long_context") or {}
        if full_input > int(thresholds.get("anthropic_long_context_input", 100000)) and ckey in lc:
            return lc[ckey]
        return anth_tbl[ckey]
    return None


def card_ratios(card: Optional[dict[str, float]]) -> Optional[dict[str, float]]:
    if not card:
        return None
    inp = float(card.get("input") or 0.0)
    if inp <= 0.0:
        return None
    cw5 = float(card.get("cache_write", inp * 1.25))
    cw1 = float(card.get("cache_write_1h", inp * 2.0))
    cr = float(card.get("cache_read", 0.0))
    out = float(card.get("output", 0.0))
    return {
        "input": 1.0,
        "cache_write_5m": cw5 / inp,
        "cache_write_1h": cw1 / inp,
        "cache_read": cr / inp,
        "output": out / inp,
        "input_rate_per_m": inp,
    }


def oneshot_unit_mult(card: dict[str, float], cache_class: Optional[tuple[int, int, int, int]]) -> tuple[float, str]:
    """Input-equivalent arrival multiplier mirroring _measure/savings._counted_oneshot_rate."""
    inp = float(card.get("input") or 0.0)
    if inp <= 0.0:
        return 1.0, "floor"
    cw5 = float(card.get("cache_write", inp))
    if cw5 <= inp:
        return 1.0, "exact"
    if cache_class:
        written, one_hour, _five_min, read = cache_class
        if written > 0:
            cw1 = float(card.get("cache_write_1h", cw5))
            share = min(1.0, max(0.0, one_hour / written))
            rate = share * cw1 + (1.0 - share) * cw5
            return rate / inp, "class"
        if written == 0 and read == 0:
            return 1.0, "exact"
    return 1.0, "floor"


def reread_unit_mult(
    card: dict[str, float],
    cache_class: Optional[tuple[int, int, int, int]],
    tokens: int,
    context: Optional[int],
    removal_context: Optional[int],
) -> tuple[float, bool]:
    """Input-equivalent reread multiplier mirroring _measure/counted_pricing_v5.reread_turn_rate."""
    inp = float(card.get("input") or 0.0)
    base_rate = float(card.get("cache_read", 0.0))
    base_mult = (base_rate / inp) if inp > 0.0 else 0.1
    if _is_rebuild(cache_class, tokens, context, removal_context):
        mult, basis = oneshot_unit_mult(card, cache_class)
        if basis in ("class", "exact") and mult >= base_mult:
            return mult, True
    return base_mult, False


@dataclass
class RequestRecord:
    req_index: int
    runtime: str
    raw_model: str
    safe_model: str
    has_usage: bool
    fresh_input: int
    raw_input: int
    cache_read: int
    cache_write_5m: int
    cache_write_1h: int
    cache_write_unsplit: int
    output: int
    reasoning_output: int
    epoch_full: int
    epoch_any: int
    after_full_compaction: bool
    prefix_tokens: int
    observed_ctx: dict[str, int] = field(default_factory=dict)

    @property
    def cache_write_total(self) -> int:
        return self.cache_write_5m + self.cache_write_1h

    @property
    def full_input(self) -> int:
        return self.fresh_input + self.cache_read + self.cache_write_5m + self.cache_write_1h

    @property
    def cache_class(self) -> Optional[tuple[int, int, int, int]]:
        if not self.has_usage:
            return None
        return (self.cache_write_total, self.cache_write_1h, self.cache_write_5m, self.cache_read)


def request_class(req: RequestRecord, is_first_with_usage: bool) -> str:
    if not req.has_usage:
        return "no_usage"
    if req.after_full_compaction:
        return "post_compaction_rebuild"
    if is_first_with_usage:
        return "first_turn"
    cw = req.cache_write_total
    if req.cache_read > 0 and cw == 0:
        return "warm_cache_hit"
    if req.cache_read > 0 and cw > 0:
        return "cache_write_extension"
    if req.cache_read == 0 and cw > 0:
        return "cold_or_rebuild"
    return "uncached"


def _ctx_bucket(ctx: int) -> str:
    for name, lo, hi in CONTEXT_SIZE_BUCKETS:
        if ctx >= lo and (hi is None or ctx < hi):
            return name
    return CONTEXT_SIZE_BUCKETS[-1][0]


def reference_units_for_req(req: RequestRecord) -> dict[str, float]:
    return {
        "fresh_input": req.fresh_input * REF_MULTIPLIERS["fresh_input"],
        "cache_read": req.cache_read * REF_MULTIPLIERS["cache_read"],
        "cache_write_5m": req.cache_write_5m * REF_MULTIPLIERS["cache_write_5m"],
        "cache_write_1h": req.cache_write_1h * REF_MULTIPLIERS["cache_write_1h"],
        "output": req.output * REF_MULTIPLIERS["output"],
    }


def aggregate_billing(sessions_requests: list[list[RequestRecord]]) -> dict[str, Any]:
    """Compute disjoint billing, 5m vs 1h writes, per-request cards, classes, and context stats."""
    disjoint = Counter()
    ref_totals = {"fresh_input": 0.0, "cache_read": 0.0, "cache_write_5m": 0.0, "cache_write_1h": 0.0, "output": 0.0}
    mc_by_class = {"input": 0.0, "cache_write_5m": 0.0, "cache_write_1h": 0.0, "cache_read": 0.0, "output": 0.0}
    mc_priced_reqs, mc_unpriced_reqs, mc_unpriced_tok, mc_cost_usd = 0, 0, 0, 0.0
    by_runtime: dict[str, dict[str, Any]] = {}
    by_model: dict[str, dict[str, Any]] = {}
    by_class: dict[str, dict[str, Any]] = {}
    ctx_sizes: list[int] = []
    ctx_buckets: Counter = Counter()

    for reqs in sessions_requests:
        seen_usage = False
        for req in reqs:
            if not req.has_usage:
                continue
            is_first = not seen_usage
            seen_usage = True
            rcls = request_class(req, is_first)

            disjoint["fresh_input"] += req.fresh_input
            disjoint["cache_read"] += req.cache_read
            disjoint["cache_write_5m"] += req.cache_write_5m
            disjoint["cache_write_1h"] += req.cache_write_1h
            disjoint["cache_write_unsplit_to_5m"] += req.cache_write_unsplit
            disjoint["output"] += req.output
            disjoint["reasoning_output"] += req.reasoning_output

            ru = reference_units_for_req(req)
            ru_sum = sum(ru.values())
            for k, v in ru.items():
                ref_totals[k] += v

            card = resolve_model_card(req.raw_model, full_input=req.full_input)
            ratios = card_ratios(card)
            mc_req_units = 0.0
            if ratios is not None:
                mc_priced_reqs += 1
                u_in = req.fresh_input * 1.0
                u_w5 = req.cache_write_5m * ratios["cache_write_5m"]
                u_w1 = req.cache_write_1h * ratios["cache_write_1h"]
                u_cr = req.cache_read * ratios["cache_read"]
                u_out = req.output * ratios["output"]
                mc_by_class["input"] += u_in
                mc_by_class["cache_write_5m"] += u_w5
                mc_by_class["cache_write_1h"] += u_w1
                mc_by_class["cache_read"] += u_cr
                mc_by_class["output"] += u_out
                mc_req_units = u_in + u_w5 + u_w1 + u_cr + u_out
                mc_cost_usd += mc_req_units * ratios["input_rate_per_m"] / 1e6
            else:
                mc_unpriced_reqs += 1
                mc_unpriced_tok += req.fresh_input + req.cache_read + req.cache_write_total + req.output

            rt_slot = by_runtime.setdefault(req.runtime, {
                "requests": 0, "fresh_input": 0, "cache_read": 0,
                "cache_write_5m": 0, "cache_write_1h": 0, "output": 0, "reference_units": 0.0,
            })
            rt_slot["requests"] += 1
            rt_slot["fresh_input"] += req.fresh_input
            rt_slot["cache_read"] += req.cache_read
            rt_slot["cache_write_5m"] += req.cache_write_5m
            rt_slot["cache_write_1h"] += req.cache_write_1h
            rt_slot["output"] += req.output
            rt_slot["reference_units"] += ru_sum

            m_slot = by_model.setdefault(req.safe_model, {
                "requests": 0, "fresh_input": 0, "cache_read": 0,
                "cache_write_5m": 0, "cache_write_1h": 0, "output": 0,
                "reference_units": 0.0, "model_card_units": 0.0, "priced": ratios is not None,
            })
            m_slot["requests"] += 1
            m_slot["fresh_input"] += req.fresh_input
            m_slot["cache_read"] += req.cache_read
            m_slot["cache_write_5m"] += req.cache_write_5m
            m_slot["cache_write_1h"] += req.cache_write_1h
            m_slot["output"] += req.output
            m_slot["reference_units"] += ru_sum
            m_slot["model_card_units"] += mc_req_units
            m_slot["priced"] = m_slot["priced"] and (ratios is not None)

            c_slot = by_class.setdefault(rcls, {
                "requests": 0, "fresh_input": 0, "cache_read": 0, "cache_write": 0, "reference_units": 0.0,
            })
            c_slot["requests"] += 1
            c_slot["fresh_input"] += req.fresh_input
            c_slot["cache_read"] += req.cache_read
            c_slot["cache_write"] += req.cache_write_total
            c_slot["reference_units"] += ru_sum

            ctx = req.full_input
            ctx_sizes.append(ctx)
            ctx_buckets[_ctx_bucket(ctx)] += 1

    for d in (by_runtime, by_model, by_class):
        for slot in d.values():
            slot["reference_units"] = round(slot["reference_units"], 2)
            if "model_card_units" in slot:
                slot["model_card_units"] = round(slot["model_card_units"], 2)

    ctx_sorted = sorted(ctx_sizes)
    p90 = ctx_sorted[min(len(ctx_sorted) - 1, int(math.ceil(0.9 * len(ctx_sorted)) - 1))] if ctx_sorted else 0
    ref_rounded = {k: round(v, 2) for k, v in ref_totals.items()}
    ref_rounded["total"] = round(sum(ref_totals.values()), 2)
    explicit_5m = max(0, disjoint["cache_write_5m"] - disjoint["cache_write_unsplit_to_5m"])

    return {
        "disjoint_tokens": {
            "fresh_input": disjoint["fresh_input"],
            "cache_read": disjoint["cache_read"],
            "cache_write_5m": disjoint["cache_write_5m"],
            "cache_write_1h": disjoint["cache_write_1h"],
            "cache_write_unsplit_to_5m": disjoint["cache_write_unsplit_to_5m"],
            "output": disjoint["output"],
            "reasoning_output": disjoint["reasoning_output"],
        },
        "reference_multipliers": dict(REF_MULTIPLIERS),
        "reference_units": ref_rounded,
        "model_card_pricing": {
            "priced_requests": mc_priced_reqs,
            "unpriced_requests": mc_unpriced_reqs,
            "unpriced_tokens": mc_unpriced_tok,
            "units_total": round(sum(mc_by_class.values()), 2),
            "units_by_class": {k: round(v, 2) for k, v in mc_by_class.items()},
            "cost_usd_total": round(mc_cost_usd, 6),
        },
        "by_runtime": dict(sorted(by_runtime.items())),
        "by_model": dict(sorted(by_model.items())),
        "by_ttl": {
            "5m_explicit": explicit_5m,
            "1h_explicit": disjoint["cache_write_1h"],
            "unsplit_default_5m": disjoint["cache_write_unsplit_to_5m"],
        },
        "by_request_class": dict(sorted(by_class.items())),
        "context_size": {
            "requests": len(ctx_sorted),
            "median": round(statistics.median(ctx_sorted)) if ctx_sorted else 0,
            "mean": round(sum(ctx_sorted) / len(ctx_sorted), 2) if ctx_sorted else 0.0,
            "p90": p90,
            "max": ctx_sorted[-1] if ctx_sorted else 0,
            "buckets": {name: ctx_buckets[name] for name, _, _ in CONTEXT_SIZE_BUCKETS},
        },
    }


def _allocate_proportional(weights: dict[str, int], target: int) -> dict[str, int]:
    """Exact integer largest-remainder allocation summing strictly to target."""
    total = sum(weights.values())
    if target <= 0 or total <= 0:
        return {k: 0 for k in weights}
    raw = {k: (v * target) / total for k, v in weights.items()}
    floors = {k: int(math.floor(x)) for k, x in raw.items()}
    rem = target - sum(floors.values())
    if rem > 0:
        order = sorted(weights.keys(), key=lambda k: (-(raw[k] - floors[k]), k))
        for k in order[:rem]:
            floors[k] += 1
    return floors


def aggregate_context_attribution(sessions_requests: list[list[RequestRecord]]) -> dict[str, Any]:
    """Attribute per-request cached context to prefix, injections, user, assistant, tools, unattributed."""
    obs_keys = ("prefix", "injections", "user", "assistant_text", "tool_calls", "tool_results")
    obs_totals: Counter = Counter()
    attr_totals: Counter = Counter()
    reqs_total = 0
    reqs_with_cr = 0
    total_cr = 0

    for reqs in sessions_requests:
        for req in reqs:
            reqs_total += 1
            obs = {k: max(0, int(req.observed_ctx.get(k, 0))) for k in obs_keys}
            for k, v in obs.items():
                obs_totals[k] += v
            if req.has_usage and req.cache_read > 0:
                reqs_with_cr += 1
                cr = req.cache_read
                total_cr += cr
                obs_sum = sum(obs.values())
                if obs_sum <= cr:
                    for k, v in obs.items():
                        attr_totals[k] += v
                    attr_totals["unattributed"] += cr - obs_sum
                else:
                    alloc = _allocate_proportional(obs, cr)
                    for k, v in alloc.items():
                        attr_totals[k] += v

    attributed = {}
    for k in ATTR_BUCKETS:
        tok = attr_totals[k]
        attributed[k] = {
            "tokens": tok,
            "mean_per_request": round(tok / reqs_with_cr, 2) if reqs_with_cr > 0 else 0.0,
            "pct": round(tok * 100.0 / total_cr, 2) if total_cr > 0 else 0.0,
        }
    obs_dict = {k: obs_totals[k] for k in obs_keys}
    obs_dict["total"] = sum(obs_dict.values())
    return {
        "requests_total": reqs_total,
        "requests_with_cache_read": reqs_with_cr,
        "total_cache_read_tokens": total_cr,
        "attributed_cache_read": attributed,
        "observed_token_requests": obs_dict,
    }


def merge_spans(spans: list[tuple[int, int]], length: int) -> list[tuple[int, int]]:
    """Return sorted disjoint character intervals clamped to [0, length]."""
    clamped = sorted((max(0, a), min(length, b)) for a, b in spans if min(length, b) > max(0, a))
    if not clamped:
        return []
    merged: list[tuple[int, int]] = [clamped[0]]
    for a, b in clamped[1:]:
        pa, pb = merged[-1]
        if a <= pb:
            merged[-1] = (pa, max(pb, b))
        else:
            merged.append((a, b))
    return merged


def remove_spans(text: str, merged: list[tuple[int, int]]) -> str:
    """Remove sorted disjoint char spans from text."""
    if not merged:
        return text
    parts: list[str] = []
    cur = 0
    for a, b in merged:
        if a > cur:
            parts.append(text[cur:a])
        cur = b
    if cur < len(text):
        parts.append(text[cur:])
    return "".join(parts)


def _span_covered(span: tuple[int, int], merged: list[tuple[int, int]]) -> bool:
    a, b = span
    for ma, mb in merged:
        if ma <= a and b <= mb:
            return True
        if ma > a:
            break
    return False


def _encode_remaining_search(
    base_text: str,
    removed: list[tuple[int, int]],
    search_info: Optional[_parse.SearchInfo],
) -> tuple[str, bool]:
    """Run lossless Lever 5 adjacent-run grouping ONLY on spans not already removed."""
    if not (search_info and search_info.is_search and search_info.has_repeated_prefix
            and search_info.reconstruction_ok and search_info.grouping_items):
        return remove_spans(base_text, removed), False
    # Identify suffix/prefix outside the grouping items (e.g. wrapper or system-reminder)
    first_start = search_info.grouping_items[0][3][0]
    last_end = search_info.grouping_items[-1][3][1]
    prefix_text = remove_spans(base_text[:first_start], merge_spans(removed, first_start)) if first_start > 0 else ""
    suffix_removed = [(a - last_end, b - last_end) for a, b in removed if b > last_end]
    suffix_text = remove_spans(base_text[last_end:], merge_spans(suffix_removed, len(base_text) - last_end)) if last_end < len(base_text) else ""

    rem_items = [
        (pfx, suf, ln)
        for pfx, suf, ln, sp in search_info.grouping_items
        if not _span_covered(sp, removed)
    ]
    if not rem_items:
        return prefix_text + suffix_text, True
    rem_body = "".join(ln for _, _, ln in rem_items)
    encoded = _parse.encode_adjacent_runs(rem_items)
    if _parse.decode_adjacent_runs(encoded) != rem_body:
        return prefix_text + rem_body + suffix_text, False
    return prefix_text + encoded + suffix_text, True


@dataclass
class CallSpanAttribution:
    l3_owned: int
    l5_owned: int
    l2_owned: int
    l4_owned: int
    proven_3_5: int
    combined_2_3_5: int
    combined_2_3_4_5: int
    naive_overlap_eliminated: int


def compute_call_span_attribution(
    raw: str,
    call_tokens: int,
    *,
    base_text: str,
    l3_spans: list[tuple[int, int]],
    l2_spans: list[tuple[int, int]],
    l2_fallback_avoid: int,
    l4_spans: list[tuple[int, int]],
    is_l4_reread: bool,
    search_info: Optional[_parse.SearchInfo],
    l2_standalone: int,
    l3_standalone: int,
    l5_standalone: int,
) -> CallSpanAttribution:
    """Assign each removed span ONE owner and price delivered output once."""
    length = len(base_text)
    base_tok = _replay.estimate_billed(base_text)
    cap = call_tokens

    # Owner 1: Lever 3 (proven reuse)
    m3 = merge_spans(l3_spans, length)
    after_3 = remove_spans(base_text, m3)
    tok_after_3 = _replay.estimate_billed(after_3)
    l3_owned = min(cap, max(0, base_tok - tok_after_3))

    # Owner 2: Lever 5 (lossless adjacent-run grouping on remaining lines only)
    after_3_5, _ = _encode_remaining_search(base_text, m3, search_info)
    tok_after_3_5 = min(tok_after_3, _replay.estimate_billed(after_3_5))
    l5_owned = min(max(0, cap - l3_owned), max(0, tok_after_3 - tok_after_3_5))

    # Owner 3: Lever 2 (heuristic read planning on remaining non-owned spans only)
    m23 = merge_spans(m3 + l2_spans, length)
    if l2_spans:
        after_2_3_5, _ = _encode_remaining_search(base_text, m23, search_info)
        tok_after_2_3_5 = min(tok_after_3_5, _replay.estimate_billed(after_2_3_5))
        l2_owned = min(max(0, cap - l3_owned - l5_owned), max(0, tok_after_3_5 - tok_after_2_3_5))
    elif l2_fallback_avoid > 0:
        l2_owned = min(max(0, cap - l3_owned - l5_owned), tok_after_3_5, l2_fallback_avoid)
        tok_after_2_3_5 = max(0, tok_after_3_5 - l2_owned)
    else:
        tok_after_2_3_5 = tok_after_3_5
        l2_owned = 0

    # Owner 4: Lever 4 (post-compaction reread on remaining non-owned spans)
    if is_l4_reread:
        eff_l4 = l4_spans if l4_spans else [(0, length)]
        m234 = merge_spans(m23 + eff_l4, length)
        after_2_3_4_5, _ = _encode_remaining_search(base_text, m234, search_info)
        tok_after_2_3_4_5 = min(tok_after_2_3_5, _replay.estimate_billed(after_2_3_4_5))
        l4_owned = min(max(0, cap - l3_owned - l5_owned - l2_owned), max(0, tok_after_2_3_5 - tok_after_2_3_4_5))
    else:
        l4_owned = 0

    proven_3_5 = l3_owned + l5_owned
    combined_2_3_5 = proven_3_5 + l2_owned
    combined_2_3_4_5 = combined_2_3_5 + l4_owned
    naive_2_3_5 = min(cap, l2_standalone + l3_standalone + l5_standalone)
    overlap_elim = max(0, naive_2_3_5 - combined_2_3_5)
    return CallSpanAttribution(
        l3_owned=l3_owned,
        l5_owned=l5_owned,
        l2_owned=l2_owned,
        l4_owned=l4_owned,
        proven_3_5=proven_3_5,
        combined_2_3_5=combined_2_3_5,
        combined_2_3_4_5=combined_2_3_4_5,
        naive_overlap_eliminated=overlap_elim,
    )


def score_call_persistence(
    tokens: int,
    arrival_req_idx: Optional[int],
    call_epoch_any: int,
    requests: list[RequestRecord],
) -> tuple[float, float, int, int]:
    """Price removal arrival + later hits until actual eviction or compaction.

    Returns (arrival_units, later_hit_units, later_hits_count, rebuild_turns).
    """
    if tokens <= 0 or arrival_req_idx is None or arrival_req_idx >= len(requests):
        return 0.0, 0.0, 0, 0
    arrival = requests[arrival_req_idx]
    if arrival.epoch_any != call_epoch_any:
        return 0.0, 0.0, 0, 0

    card_arr = resolve_model_card(arrival.raw_model, full_input=arrival.full_input) or _REF_CARD
    arr_mult, _ = oneshot_unit_mult(card_arr, arrival.cache_class)
    arrival_units = tokens * arr_mult
    removal_ctx = arrival.full_input if arrival.has_usage else None

    later_units = 0.0
    later_hits = 0
    rebuild_turns = 0
    for r_idx in range(arrival_req_idx + 1, len(requests)):
        req = requests[r_idx]
        # Stop at actual eviction or full compaction boundary!
        if req.epoch_any != call_epoch_any:
            break
        card_r = resolve_model_card(req.raw_model, full_input=req.full_input) or _REF_CARD
        req_ctx = req.full_input if req.has_usage else None
        mult, is_miss = reread_unit_mult(card_r, req.cache_class, tokens, req_ctx, removal_ctx)
        later_units += tokens * mult
        later_hits += 1
        if is_miss:
            rebuild_turns += 1
    return arrival_units, later_units, later_hits, rebuild_turns
