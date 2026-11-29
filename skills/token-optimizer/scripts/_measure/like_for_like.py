"""Like-for-like transformation pricing.

Both transformation arms are priced at the CURRENT reference card for the model
family that did the work. Generation movement inside one priced family (Opus
4.x -> Opus 5.x, Sonnet 4.6 -> Sonnet 5.x, gpt-5-codex -> gpt-5.4,
gemini-2.5-pro -> gemini-3-pro) therefore cannot appear as a Token Optimizer
saving or loss. Movement between families/providers still changes the priced
cost, because routing routine work to a cheaper family is a real behavior
change. Unknown models stay unpriced (R10); they are never silently borrowed.
"""

from . import model_families

_CLASSES = ("fresh_input", "cache_read", "cache_create_5m", "cache_create_1h",
            "output", "unsplit")


def _num(value):
    try:
        return float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0


def model_key(facade, model):
    """Stable comparison group for a recorded model id.

    `_normalize_model_name` collapses Claude generation ids to their family while
    leaving foreign provider ids intact. The group key must be stable across pricing
    updates; valuation resolves the newest reference card at measurement time.
    """
    if not isinstance(model, str) or not model.strip():
        return None
    try:
        key = facade._normalize_model_name(model)
    except Exception:
        key = None
    # sonnet_legacy exists for historical exact-card pricing. For a like-for-like
    # transformation it is still the Sonnet family and must use the same reference
    # bucket as newer Sonnets.
    if key == "sonnet_legacy":
        key = "sonnet"
    if key in ("opus", "sonnet", "haiku", "fable"):
        return key
    return model_families.foreign_group_key(facade, model) or key or model.strip().lower()


def empty_classes():
    return {key: 0.0 for key in _CLASSES}


def add_parts(classes, parts, multiplier=1.0):
    """Add one per-model class bucket, normalizing legacy key spellings."""
    if not isinstance(parts, dict):
        return
    # cache_create is the TOTAL write volume, with cache_create_1h/5m its TTL
    # split. Treating it as an additional unsplit bucket double-counts every
    # modern write. Follow _add_routing_buckets: only the unaccounted remainder
    # is priced as 5-minute writes.
    cc = _num(parts.get("cache_create"))
    write1 = _num(parts.get("cache_create_1h"))
    write5 = _num(parts.get("cache_create_5m"))
    write5 += max(0.0, cc - write1 - write5)
    classes["fresh_input"] += (_num(parts.get("fresh_input")) + _num(parts.get("input"))) * multiplier
    classes["cache_read"] += _num(parts.get("cache_read")) * multiplier
    classes["cache_create_5m"] += write5 * multiplier
    classes["cache_create_1h"] += write1 * multiplier
    classes["output"] += _num(parts.get("output")) * multiplier
    classes["unsplit"] += _num(parts.get("unsplit")) * multiplier


def merge_model_classes(into, extra, scale=1.0):
    """Merge {model_group: class bucket}; safe for frozen-anchor state copies."""
    if not isinstance(extra, dict):
        return into
    for model, parts in extra.items():
        if not isinstance(model, str) or not isinstance(parts, dict):
            continue
        target = into.setdefault(model, empty_classes())
        for key in _CLASSES:
            target[key] = target.get(key, 0.0) + _num(parts.get(key)) * scale
    return into


def scale_model_classes(classes, scale):
    return merge_model_classes({}, classes, scale)


def total_tokens(classes):
    if isinstance(classes, dict) and all(not isinstance(v, dict) for v in classes.values()):
        return sum(_num(classes.get(key)) for key in _CLASSES)
    total = 0.0
    for parts in (classes or {}).values():
        if isinstance(parts, dict):
            total += sum(_num(parts.get(key)) for key in _CLASSES)
    return total


def _class_vector_from_row(facade, row):
    try:
        fresh, write, read, output = facade._session_token_vector(row[:5])
    except Exception:
        fresh, write, read, output = 0.0, 0.0, 0.0, 0.0
    classes = empty_classes()
    classes["fresh_input"] = fresh
    # Preserve the 5m/1h write split when the row carries it. `_session_token_vector`
    # clamps the combined write against input; scale the recorded split into that
    # clamped total rather than pretending every write was 5-minute TTL.
    write5, write1 = _num(row[2]), _num(row[3])
    recorded = write5 + write1
    if write > 0 and recorded > 0:
        classes["cache_create_5m"] = write * max(0.0, write5) / recorded
        classes["cache_create_1h"] = write * max(0.0, write1) / recorded
    else:
        classes["cache_create_5m"] = write
    classes["cache_read"] = read
    classes["output"] = output
    return classes


def rows_to_model_classes(facade, rows):
    """Aggregate detailed per-model classes from `_price_parent_rows` rows.

    Modern rows carry model_usage_breakdown_json. Older rows only carry the session
    model mix; for those, the session's total class vector is allocated across that
    mix. The allocation is labelled estimated through `estimated_tokens` by the
    caller if needed, but it preserves the total volume instead of dropping it.
    """
    import json
    out = {}
    for row in rows or ():
        detailed = False
        try:
            breakdown = json.loads(row[9]) if row[9] else {}
        except Exception:
            breakdown = {}
        if isinstance(breakdown, dict) and breakdown:
            for model, parts in breakdown.items():
                key = model_key(facade, model)
                if key and isinstance(parts, dict):
                    before = total_tokens(out.get(key) or {})
                    add_parts(out.setdefault(key, empty_classes()), parts)
                    detailed = detailed or total_tokens(out.get(key) or {}) > before
        if detailed:
            continue
        weights = None
        for blob_index in (5, 6):
            try:
                raw = json.loads(row[blob_index]) if len(row) > blob_index and row[blob_index] else {}
            except Exception:
                raw = {}
            if isinstance(raw, dict) and raw:
                weights = {model_key(facade, model): _num(value)
                           for model, value in raw.items() if model_key(facade, model)}
                weights = {model: value for model, value in weights.items() if value > 0}
                if weights:
                    break
        vector = _class_vector_from_row(facade, row)
        if not weights:
            fallback = None
            for default in ("_default_model_for_runtime", "_default_model"):
                try:
                    fallback = model_key(facade, getattr(facade, default)())
                    if fallback:
                        break
                except Exception:
                    continue
            weights = {fallback or "unknown": 1.0}
        total = sum(weights.values()) or 1.0
        for model, weight in weights.items():
            target = out.setdefault(model, empty_classes())
            share = weight / total
            for key in _CLASSES:
                target[key] += vector.get(key, 0.0) * share
    return out


def value_model_classes(facade, model_classes):
    """Value class buckets at today's reference card per model family.

    Returns None when no usable volume exists. Coverage is priced tokens / all
    tokens, including cache reads in the denominator because they are real billed
    volume in this comparison. Unsplit tokens use the fresh-input rate as a stated
    minimum rather than being silently dropped.
    """
    usd = 0.0
    priced_tokens = 0.0
    all_tokens = 0.0
    unsplit_tokens = 0.0
    unpriced_tokens = 0.0
    unpriced_models = set()
    references = {}
    for key, parts in (model_classes or {}).items():
        if not isinstance(parts, dict):
            continue
        volume = sum(_num(parts.get(k)) for k in _CLASSES)
        if volume <= 0:
            continue
        all_tokens += volume
        try:
            reference = facade._routing_reference_model(key)
            rates = facade._routing_class_rates(reference or key)
        except Exception:
            reference, rates = key, None
        references[key] = reference or key
        if not rates:
            unpriced_tokens += volume
            unpriced_models.add(key)
            continue
        cost = (
            _num(parts.get("fresh_input")) * _num(rates.get("fresh_input")) +
            _num(parts.get("output")) * _num(rates.get("output")) +
            _num(parts.get("cache_read")) * _num(rates.get("cache_read")) +
            _num(parts.get("cache_create_5m")) * _num(rates.get("cache_create_5m")) +
            _num(parts.get("cache_create_1h")) * _num(rates.get("cache_create_1h")) +
            _num(parts.get("unsplit")) * _num(rates.get("fresh_input"))
        ) / 1_000_000.0
        unsplit_tokens += _num(parts.get("unsplit"))
        usd += cost
        priced_tokens += volume
    if all_tokens <= 0:
        return None
    return {
        "usd": usd,
        "coverage": priced_tokens / all_tokens,
        "priced_tokens": priced_tokens,
        "total_tokens": all_tokens,
        "unpriced_tokens": unpriced_tokens,
        "unpriced_models": sorted(unpriced_models),
        "unsplit_tokens": unsplit_tokens,
        "reference_models": references,
    }


def usable_value(facade, metrics, minimum_coverage=0.80):
    classes = (metrics or {}).get("model_classes")
    valued = value_model_classes(facade, classes)
    if valued and valued["coverage"] >= minimum_coverage:
        return valued
    return None


def price_arms(facade, before, now, own=None, minimum_coverage=0.80):
    """Choose the best honest like-for-like dollar value for both arms.

    Detailed per-model evidence is preferred. The older own-average card is a
    degraded fallback for anchors pinned before that evidence existed; the fixed
    card is the last resort. Returns (before_usd, now_usd, basis, detail).
    """
    before_usd, now_usd = before["flat_usd"], now["flat_usd"]
    like_before = usable_value(facade, before, minimum_coverage)
    like_now = usable_value(facade, now, minimum_coverage)
    if like_before and like_now:
        return like_before["usd"], like_now["usd"], "current_model_reference", {
            "before": like_before, "now": like_now}
    if callable(own):
        own = own()
    if own:
        return own["before_usd"], own["now_usd"], "own_prices", None
    return before_usd, now_usd, "fixed_card", None


def price_basis_label(basis):
    return ("the same current model-family reference prices"
            if basis == "current_model_reference" else
            "your current average prices" if basis == "own_prices" else
            "one fixed fallback price card")


def pool_price_disclosures(pool):
    """JSON-safe pricing provenance for `_weight_pool_payload`."""
    detail = (pool or {}).get("price_detail") or {}
    before, now = detail.get("before") or {}, detail.get("now") or {}
    return {
        "price_coverage": now.get("coverage"),
        "before_price_coverage": before.get("coverage"),
        "unpriced_tokens": round(float(now.get("unpriced_tokens") or 0.0)),
        "unpriced_models": now.get("unpriced_models"),
        "unsplit_tokens_priced_at_input": round(float(now.get("unsplit_tokens") or 0.0)),
        "reference_models": now.get("reference_models"),
    }


def method_disclosures(weight_pool, subagent_window=None):
    """Machine-readable reconciliation of the transformation's accounting choices."""
    if not weight_pool:
        return {}
    price_basis = weight_pool.get("price_basis") or "fixed_card"
    unit = weight_pool.get("work_unit") or "api_call"
    return {
        # Do not add `_subagent_pool_savings` on top of the work-normalized pool:
        # session_activity prefers daily_usage_json, the COMBINED parent+delegated
        # usage map written by collection, so delegated requests are already inside
        # both weight-pool arms. subagent_window_* remains a drill-down diagnostic;
        # adding its delta here would double count the same billed requests.
        "subagent_accounting": {
            "included_in_session_weight_pool": True,
            "counted_when_to_caused": True,
            "counting_method": ("inside the work-normalized pool: nested delegated usage/calls are "
                                "combined into parent rows, and standalone sidechain rows are "
                                "included only when request-claim parser evidence makes them disjoint"),
            "separate_delta_added": False,
            "diagnostic_actual_usd": round(float((subagent_window or {}).get("actual_usd") or 0.0), 2),
            "diagnostic_counterfactual_usd": round(float((subagent_window or {}).get("counterfactual_usd") or 0.0), 2),
            "diagnostic_transformation_usd": round(float((subagent_window or {}).get("transformation_usd") or 0.0), 2),
            "reason": ("Nested subagent tokens/calls are already combined into parent rows; "
                       "standalone sidechain rows are included only when request-claim parser "
                       "evidence makes them disjoint. A TO-caused reduction is therefore counted "
                       "in the pool itself. The raw subagent scan overlaps those rows, so its "
                       "delta is drill-down evidence only; adding it would double count."),
        },
        "cost_per_message_comparison": {
            "same_price_basis": price_basis == "current_model_reference",
            "trend_price_basis": "current_model_reference",
            "transformation_price_basis": price_basis,
            "trend_unit": "message",
            "transformation_unit": unit,
            "difference_reason": (
                "Both cards now use the same current per-model-family reference prices, "
                "but the trend is cost per message while the transformation is cost per "
                f"{unit}. A change in messages per API call can move the two indices "
                "differently even when their price basis is identical."
                if unit == "api_call" else
                "Both cards now use the same current per-model-family reference prices, "
                "but the transformation cross-check can use API calls while the trend uses "
                "messages. A change in messages per API call can move them differently."
            ),
        },
    }
