"""Price a weekly activity window while reporting missing transcript coverage."""

import os

# Transcripts are append-only, so a file last modified before the window opened
# holds no record stamped inside it. One day of slack covers clock adjustments.
_SETTLED_SLACK_SECONDS = 86400


def _merge_model_usage(into, extra):
    for model, tokens in (extra or {}).items():
        try:
            value = float(tokens or 0)
        except (TypeError, ValueError):
            continue
        if value > 0:
            into[model] = into.get(model, 0) + value
    return into


def _merge_breakdown(into, extra):
    for model, parts in (extra or {}).items():
        if not isinstance(parts, dict):
            continue
        target = into.setdefault(model, {})
        for key, value in parts.items():
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                target[key] = target.get(key, 0) + value
            elif key == "requests" and isinstance(value, list):
                target[key] = list(target.get(key) or []) + list(value)
            elif key not in target:
                target[key] = value
    return into


def _settled_before(paths, start):
    """True when every file was last written well before ``start``.

    Such a transcript contributes nothing to the window, so it is not parsed.
    Any stat failure answers False and the file is parsed as before.
    """
    cutoff = start.timestamp() - _SETTLED_SLACK_SECONDS
    try:
        return all(os.stat(p).st_mtime < cutoff for p in paths)
    except (OSError, ValueError, OverflowError):
        return False


def _parse(facade, path, start, end):
    """One transcript's activity inside the window, kept between report commands.

    ``end`` moves with every build. In a file last written before it, no record
    is stamped after it, so the stored slice depends on ``start`` alone.
    """
    def whole(value):
        # Looked at after the read: a line written while this waited for its
        # turn is cut off by ``end`` and must not be missing for good.
        try:
            return (value is not None and not (isinstance(value, dict) and value.get("incomplete"))
                    and os.stat(path).st_mtime <= end.timestamp())
        except (OSError, ValueError, OverflowError):
            return False

    from . import report_work, usage_evidence
    return report_work.cached(
        "week", path, lambda: facade._parse_session_jsonl(path, window_start=start, window_end=end),
        extra=(start.isoformat(), bool(facade._use_codex_session_adapter(path)),
               usage_evidence.inventory_generation(facade)),
        valid=whole)


def price(facade, conn, start, end, tier):
    paths = conn.execute(
        "SELECT jsonl_path, date, last_activity_day, cost_usd FROM session_log "
        "WHERE input_tokens IS NOT NULL AND COALESCE(is_sidechain,0)=0").fetchall()
    # Compare resolved paths: a file discovered under another spelling of a
    # logged path (a symlinked config dir) is the same transcript.
    known = {os.path.realpath(str(row[0])) for row in paths}
    for path, _mtime, _ in facade._find_all_jsonl_files(None):
        real = os.path.realpath(str(path))
        if real not in known:
            paths.append((str(path), '', None, None))
            known.add(real)
    rows, missing = [], 0
    costs, missing_cost, cost_complete = 0.0, 0.0, True
    request_ledger = {}
    for name, recorded_date, last_day, recorded_cost in paths:
        path = facade.Path(name)
        if not path.exists():
            if ((last_day or recorded_date) and str(last_day or recorded_date) < start.date().isoformat()) or (recorded_date and str(recorded_date) > end.date().isoformat()):
                continue
            missing += 1
            if recorded_cost is None:
                cost_complete = False
            else:
                missing_cost += max(0.0, float(recorded_cost))
            continue
        children = facade._find_subagent_jsonl_files(path)
        if _settled_before([path, *children], start):
            continue
        parsed = _parse(facade, path, start, end)
        if parsed and parsed.get('is_sidechain'):
            continue
        if parsed:
            raw = parsed.get('request_usage')
            parsed = facade._parsed_net_of_ledger(parsed, request_ledger)
            from session_activity import replayed_replies
            replayed = replayed_replies(raw, parsed.get('request_usage'), facade._request_base_key)
            if replayed:
                parsed = dict(parsed, message_count=max(0, parsed['message_count'] - sum(replayed.values())))
        if not parsed:
            parsed = {'total_input_tokens': 0, 'total_output_tokens': 0,
                      'total_cache_create_1h': 0, 'total_cache_create_5m': 0,
                      'cache_hit_rate': 0, 'model_usage': {}, 'api_calls': 0,
                      'message_count': 0}
        inp, out = parsed['total_input_tokens'], parsed['total_output_tokens']
        cw1, cw5 = parsed['total_cache_create_1h'], parsed['total_cache_create_5m']
        child_cache_read = 0
        # Billed child requests count as API calls, as in the pre-install
        # baseline; messages stay the parent's own.
        calls = parsed['api_calls']
        combined_usage = _merge_model_usage({}, parsed.get('model_usage'))
        combined_breakdown = _merge_breakdown({}, parsed.get('model_usage_breakdown'))
        for child in children:
            cp = _parse(facade, child, start, end)
            if cp:
                cp = facade._parsed_net_of_ledger(cp, request_ledger)
                inp += cp['total_input_tokens']
                out += cp['total_output_tokens']
                cw1 += cp['total_cache_create_1h']
                cw5 += cp['total_cache_create_5m']
                child_cache_read += cp['total_cache_read']
                calls += cp.get('api_calls') or 0
                _merge_model_usage(combined_usage, cp.get('model_usage'))
                _merge_breakdown(combined_breakdown, cp.get('model_usage_breakdown'))
        if not calls and inp + out == 0:
            continue
        if recorded_cost is None:
            cost_complete = False
        else:
            costs += max(0.0, float(recorded_cost))
        parent_usage = facade.json.dumps(parsed['model_usage'])
        usage = facade.json.dumps(combined_usage)
        cache_read = float(parsed.get('total_cache_read') or 0) + child_cache_read
        hit = cache_read / inp if inp else 0
        rows.append((inp, out, cw5, cw1, hit, parent_usage, usage,
                     calls, parsed['message_count'],
                     facade.json.dumps(combined_breakdown)))
    total = len(rows) + missing
    cost_share = missing_cost / (costs + missing_cost) if cost_complete and costs + missing_cost > 0 else None
    # Beyond 5% missing, a partial workload is too incomplete to headline.
    if not total or missing / total > 0.05 or (cost_share is not None and cost_share > 0.05):
        return None
    result = facade._price_parent_rows(rows, tier)
    if result:
        result['coverage'] = {'priced_sessions': len(rows), 'total_sessions': total,
                              'missing_recorded_cost_share': cost_share}
    return result
