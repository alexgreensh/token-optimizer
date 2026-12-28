"""One token headline shared by dashboard, CLI and runway."""


def _number(value):
    try:
        return int(float(value or 0))
    except (TypeError, ValueError, OverflowError):
        return 0



def token_headline(summary):
    s = summary or {}
    pools = ('hint_followed', 'resume_lean_verified')
    verbosity = sum(max(0, _number(v.get('tokens_saved'))) for k, v in (s.get('by_category') or {}).items()
                    if str(k).startswith('verbosity') and isinstance(v, dict))
    overhead = (s.get('session_effect') or {}).get('overhead') or {}
    removed = _number(s.get('total_tokens')) - verbosity - _number(overhead.get('injected_tokens'))
    parts = {}
    for name in pools:
        pool = s.get(name) or s.get(name + '_estimated') or {}
        if isinstance(pool, dict):
            parts[name] = max(0, _number(pool.get('tokens_saved')))
            removed += parts[name]
    output = 0
    reload_avoided = parts.get('resume_lean_verified', 0)
    counted = s.get('counted_period') or {}
    available = bool(counted.get('available'))
    reread = (_number(counted.get('reread_tokens')) if available else 0) - _number(overhead.get('reread_tokens'))
    return {
        'removed_tokens': removed, 'reread_tokens': reread,
        'context_removed_tokens': removed - output - reload_avoided,
        'output_not_generated_tokens': output,
        'reload_avoided_tokens': reload_avoided,
        'total_tokens': removed + reread, 'reread_available': available,
        'removed_priced_tokens': _number(counted.get('removed_tokens')) if available else 0,
        'removed_usd': counted.get('oneshot_usd') if available else None,
        'reread_usd': counted.get('reread_usd') if available else None,
        'oneshot_prices_available': counted.get('oneshot_prices_available', True),
        'reread_prices_available': counted.get('reread_prices_available', True),
        'refresh_incomplete_events': _number(counted.get('refresh_incomplete_events')),
        'unmeasured_events': _number(counted.get('unmeasured_events')),
        'pricing_note': counted.get('pricing_note', ''),
        'oneshot_floor_note': counted.get('oneshot_floor_note', ''),
    }


def input_traffic(conn, start, end):
    """Dated parent input and output, including cache, without sidechains."""
    import json
    from . import _compat, own_price_card
    columns = {row[1] for row in conn.execute('PRAGMA table_info(session_log)')}
    parent = 'parent_daily_usage_json' if 'parent_daily_usage_json' in columns else 'NULL'
    daily = 'daily_usage_json' if 'daily_usage_json' in columns else 'NULL'
    side = 'COALESCE(is_sidechain,0)' if 'is_sidechain' in columns else '0'
    total = missing = combined = 0
    for own, merged in conn.execute('SELECT {}, {} FROM session_log WHERE {}=0 '.format(parent, daily, side) + own_price_card.own_rows_sql(_compat.facade())):
        try:
            usage = json.loads(own if own is not None else merged or 'null')
        except (TypeError, ValueError):
            usage = None
        if not isinstance(usage, dict):
            missing += 1
            continue
        combined += int(own is None and bool(usage))
        for day, models in usage.items():
            if not isinstance(day, str) or not (start <= day <= end) or not isinstance(models, dict):
                continue
            for bucket in models.values():
                if isinstance(bucket, dict):
                    total += sum(max(0, _number(bucket.get(k))) for k in
                                 ('fresh_input', 'cache_create', 'cache_read', 'output'))
    return {'tokens': total, 'complete': missing == 0 and combined == 0,
            'basis': 'dated input and output, including cache reads and writes',
            'missing_rows': missing, 'combined_rows': combined}


def _builds_page():
    """A page build has its own limits. It inherits the hook's variable from whoever
    started it, but the page it writes stays until the next build."""
    from . import archive_proof, report_work
    return report_work.building() in archive_proof.REPORTS | {archive_proof.WORKER}


def effect(days, since=None):
    import os
    if os.environ.get("TOKEN_OPTIMIZER_HOOK_STARTED_WALL") and not _builds_page():
        return {'available': False, 'reason': 'deferred'}
    try:
        from . import session_effect
        return session_effect.summary(days, since=since) if since else session_effect.summary(days)
    except Exception as err:  # never break the savings payload
        return {'available': False, 'reason': type(err).__name__}


def attach(summary, days):
    """Token headline plus the typical-session effect, coverage and fleet share."""
    if 'session_effect' not in summary:
        summary['session_effect'] = effect(days)
    summary['token_headline'] = token_headline(summary)
    return summary


def cli_headline(h, days, effect=None):
    cached = ('~{:,} re-reads avoided'.format(h['reread_tokens']) if h['reread_available']
              else 're-reads unavailable')
    text = '  ~{:,} tokens kept out of context ({} days) · ~{:,} context removed · ~{:,} output not generated · ~{:,} reload avoided · {}'.format(
        h['total_tokens'], days, h.get('context_removed_tokens', h['removed_tokens']),
        h.get('output_not_generated_tokens', 0), h.get('reload_avoided_tokens', 0), cached)
    if h['total_tokens'] < 0:
        text = '  0 tokens kept out of context ({} days) · {}'.format(days, cached)
    if effect:
        from . import session_effect
        text += ''.join('\n' + line for line in session_effect.cli_lines(effect))
    if h['refresh_incomplete_events'] or h['unmeasured_events']:
        text += '\n  Estimated; some transcript coverage or refreshes are incomplete.'
    if h['pricing_note']:
        text += '\n  ' + h['pricing_note']
    return text
