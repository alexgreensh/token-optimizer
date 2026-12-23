"""Shared savings story totals."""
from contextvars import ContextVar

_SKIP_COMPARISON = ContextVar('skip_since_install_comparison', default=False)
_INSTALL_ANCHOR = ContextVar('since_install_anchor', default=None)


def n(value, one, many=None):
    """A count with its noun: "1 event", "1,200 events"."""
    value = int(value or 0)
    return f"{value:,} {one if value == 1 else many or one + 's'}"


def since_install_summary(builder, days, since=None):
    """Skip what the since-install card never reads: the before/after comparison and
    the cache-rebuild scan, which opens every transcript since the install."""
    from . import config_cache
    token = _SKIP_COMPARISON.set(True)
    anchor_token = _INSTALL_ANCHOR.set(since)
    try:
        with config_cache.skip_cache_scan():
            return builder(days=days)
    finally:
        _INSTALL_ANCHOR.reset(anchor_token)
        _SKIP_COMPARISON.reset(token)


def skip_comparison():
    return _SKIP_COMPARISON.get()


def install_anchor():
    return _INSTALL_ANCHOR.get()

def _number(value):
    try:
        return int(float(value or 0))
    except (TypeError, ValueError, OverflowError):
        return 0


def routing_value(routing):
    """The model-choice amount in every total: a gain or nothing.

    Someone who picks a dearer model spends their own money; that is not a loss
    Token Optimizer caused. routing_credit.not_counted says so in words.
    """
    if routing.get("evidence") in ("pending", "unavailable"):
        return 0.0
    return max(0.0, float(routing.get("realized_cost_usd") or 0))


def pricing_complete(summary, counted):
    return not any((summary.get("compression_unpriced_tokens"), summary.get("round_trip_unknown"),
                    summary.get("round_trip_unpriced_tokens"), (summary.get("reprice_detail") or {}).get("unpriced_tokens"),
                    ((summary.get("session_effect") or {}).get("overhead") or {}).get("unpriced_tokens"),
                    (counted or {}).get("pricing_complete") is False,
                    (counted or {}).get("reread_pricing_complete") is False))


def costs_pending(summary):
    """Whether transcripts are still being read for Token Optimizer's own cost or for proof.

    Until every readable one was scanned the totals are too high. An archived
    result nobody has looked for yet is a saving that is still missing, and until the
    one-time correction is done, wrongly booked savings are still in.
    """
    effect = summary.get("session_effect") or {}
    left = _number((effect.get("overhead") or {}).get("pending_sessions"))
    proofs = _number(summary.get("archive_open_sessions"))
    older = proofs > 0 or bool(summary.get("correction_open"))
    pending = left > 0 or older or effect.get("reason") == "deferred"
    return {"costs_pending": pending, "costs_pending_sessions": max(left, proofs), "proofs_pending": older,
            "costs_counted": bool(effect.get("available")) and not pending}


def so_far(action):
    """The command line's ending for a total whose costs are not all counted."""
    if not action.get("costs_pending"):
        return ""
    left = action.get("costs_pending_sessions") or 0
    doing = "checking older sessions" if action.get("proofs_pending") else "counting what Token Optimizer itself added"
    return ", so far\n  i  Still {}{}. This total can still go up or down.".format(
        doing, " (" + n(left, "session") + " left)" if left else "")


def verbosity_logged(summary):
    return sum(float(row.get('cost_saved_usd') or 0) for name, row in
               (summary.get('by_category') or {}).items()
               if str(name).startswith('verbosity') and isinstance(row, dict))


def excluded_since_install(summary):
    routing_row = summary.get('model_routing') or {}
    lean_row = summary.get('resume_lean_estimated') or {}
    estimate = summary.get('verbosity_steer') or {}
    routing = (float(routing_row['realized_cost_usd']) if routing_row.get('realized_cost_usd') is not None
               and routing_row.get('evidence') not in ('pending', 'unavailable') else None)
    lean = float(lean_row['cost_saved_usd']) if lean_row.get('cost_saved_usd') is not None else None
    verbosity = (verbosity_logged(summary) + float(estimate.get('cost_saved_usd') or 0)
                 if estimate or any(str(k).startswith('verbosity') for k in (summary.get('by_category') or {})) else None)
    return {'routing': routing, 'lean_resumes': lean, 'verbosity': verbosity}


def dashboard_tokens(summary):
    measured = _number(summary.get("total_tokens"))
    if isinstance(summary.get("action_savings"), dict) and isinstance(summary.get("token_headline"), dict):
        return story_token_total(summary), measured
    hints = summary.get("hint_followed") or summary.get("hint_followed_estimated") or {}
    return measured + (_number(hints.get("tokens_saved")) if isinstance(hints, dict) else 0), measured


def story_token_total(s):
    """Match the token-bearing rows actually shown in the savings story."""
    a, h = s.get('action_savings') or {}, s.get('token_headline') or {}
    d, o = s.get('structural_detail') or {}, s.get('output_reread') or {}
    ledger = d.get('method') == 'trim_ledger'
    mt = _number(d.get('tokens_saved')) if ledger else 0
    removed = (_number(h.get('context_removed_tokens')) + _number(h.get('output_not_generated_tokens'))
               if h.get('context_removed_tokens') is not None else
               _number(h.get('removed_tokens')) - _number(h.get('reload_avoided_tokens')))
    total = removed - mt
    if a.get('reread_available') is not False:
        total += _number(h.get('reread_tokens'))
    if ledger:
        total += mt
    estimate = d.get('estimated') or {}
    if ledger and float(estimate.get('cost_saved_usd') or 0) > 0:
        total += _number(estimate.get('tokens_saved'))
    if float(o.get('cost_saved_usd') or 0) > 0:
        total += _number(o.get('tokens_saved'))
    if float(a.get('estimated_usd') or 0) - float((a.get('estimates_usd') or {}).get('output_reread') or 0) >= 0.5:
        total += _number(h.get('reload_avoided_tokens'))
    return total


NON_ANTHROPIC_RUNTIMES = {"codex", "hermes", "copilot", "opencode", "cursor", "antigravity", "grok"}


def routing_baseline_kind(routing, runtime):
    """'stated' (the user's own pre-TO share), 'measured_at_install' (the mix
    recorded at install or the earliest history), or None when routing is not
    estimated: no baseline, no Opus in it, a non-Anthropic runtime, or usage
    still being re-read."""
    routing = routing or {}
    if runtime in NON_ANTHROPIC_RUNTIMES or routing.get("evidence") in ("pending", "unavailable"):
        return None
    try:
        share = float(routing.get("baseline_opus_share") or 0)
    except (TypeError, ValueError):
        return None
    if share <= 0:
        return None
    source = routing.get("baseline_source")
    if source == "pretool_baseline" or routing.get("baseline_stated"):
        return "stated"
    if source in ("snapshot", "frozen_baseline", "history"):
        return "measured_at_install"
    return None


def last_known_windows(meters, mult, live):
    """The stored meter reading per window, kept when every live window was dropped
    for age, so the Savings page still shows the last known used share and what it
    would have been without Token Optimizer. [] while live windows exist or the
    meter never held a value. Pure; never raises."""
    if live:
        return []
    try:
        mult = float(mult)
        out = []
        for key, field, label in (("five_hour", "five_hour_pct", "5h"), ("seven_day", "seven_day_pct", "7d")):
            used = (meters or {}).get(field)
            if not isinstance(used, (int, float)) or used != used:
                continue
            without = min(100.0, used * mult)
            out.append({"key": key, "label": label, "used_pct": round(used, 1),
                        "without_used_pct": round(without, 1), "would_be_capped": without >= 99.5})
        return out
    except (TypeError, ValueError):
        return []


def record_full_bash_fetch(facade, session_id, tool_use_id, response):
    """Record a full fetch separately from savings, including repeat fetches."""
    try:
        conn = facade._init_trends_db()
        try:
            conn.execute('CREATE TABLE IF NOT EXISTS archive_full_fetches '
                         '(timestamp TEXT NOT NULL, session_id TEXT NOT NULL, '
                         'tool_use_id TEXT NOT NULL, tokens INTEGER NOT NULL)')
            conn.execute('INSERT INTO archive_full_fetches VALUES (?, ?, ?, ?)',
                         (facade.datetime.now().isoformat(), session_id, tool_use_id,
                          facade._estimate_tokens(response)))
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass


def full_bash_fetch_totals(conn, cutoff, legacy_rows, is_fixture, snapshot_dir=None):
    """Combine new fetch events with older, provably full archive debits."""
    exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='archive_full_fetches'").fetchone()
    rows = conn.execute('SELECT timestamp, session_id, tool_use_id, tokens FROM archive_full_fetches WHERE timestamp >= ?', (cutoff,)).fetchall() if exists else []
    rows = [row for row in rows if not is_fixture(row[1])]
    first = {}
    for ts, session, key, _ in rows:
        pair = (session, key)
        first[pair] = min(ts, first.get(pair, ts))
    from datetime import datetime
    def before_new(ts, pair):
        if pair not in first:
            return True
        try:
            return datetime.fromisoformat(ts).timestamp() + 2 < datetime.fromisoformat(first[pair]).timestamp()
        except (TypeError, ValueError, OSError, OverflowError):
            return False
    def verified_full(session, key):
        import json
        from pathlib import Path
        if not snapshot_dir or not session or Path(session).name != session or Path(key).name != key:
            return False
        try:
            item = json.loads((Path(snapshot_dir) / 'tool-archive' / session / (key + '.json')).read_text(encoding='utf-8'))
            return item.get('tool_name') == 'Bash' and item.get('truncated') is False
        except (OSError, ValueError, TypeError):
            return False
    legacy = [int(tokens or 0) for detail, tokens, session, ts in legacy_rows
              if detail and ' (Bash)' in detail and ' chars ' not in detail
              and verified_full(session, detail.split(' ', 1)[0])
              and before_new(ts, (session, detail.split(' ', 1)[0]))]
    return len(rows) + len(legacy), sum(int(row[3]) for row in rows) + sum(legacy)


def keepwarm_reload_value(facade, record):
    prefix = max(0, int(record.get('prefix_proxy') or 0))
    if 'cache_read' in record or 'resume_cache_read' in record:
        prefix = min(prefix, max(0, int(record.get('resume_cache_read', record.get('cache_read')) or 0)))
    # Other sessions keep the system prompt and tools warm anyway: a rebuild never wrote those again.
    prefix = max(0, prefix - max(0, int(record.get('shared_prefix') or 0)))
    if not record.get("model") or facade._normalize_model_name(record["model"]) not in facade._KEEPWARM_INPUT_USD_PER_TOKEN:
        return 0.0
    if record.get('auto_warm') and record.get('ttl_kind') == '1h':
        from .keepwarm_auto import avoided_reload
        return max(0.0, avoided_reload(facade, prefix, record.get('model')))
    from .keepwarm_economics import token_prices
    fresh, read = token_prices(facade, record.get('model'), prefix)
    ttl = record.get('ttl_kind') or 'unknown'
    write = fresh * facade._KEEPWARM_WRITE_PREMIUM.get(ttl, facade._KEEPWARM_WRITE_PREMIUM['unknown'])
    return prefix * max(0.0, write - read)


def keepwarm_pause_net(facade, record, now, rows):
    """Value a warm resume, net of actual ping costs in this pause."""
    sid = str(record.get('session_id') or '')
    start = float(record.get('ts') or 0)
    pause_key = None
    if record.get('auto_warm'):
        pause_key = record.get('pause_key') or facade._keepwarm_pause_key(sid, start)
    outcomes = [row for row in rows if str(row.get('session_id') or '') == sid
                and row.get('status') in ('ok', 'error', 'timeout')
                and (pause_key is None or row.get('pause_key') == pause_key)
                and start <= float(row.get('ts') or 0) <= now]
    if len(outcomes) < len(record.get('pings_fired') or []):
        return None
    estimate = facade._keepwarm_ping_cost_est(record.get('prefix_proxy'), record.get('model'))
    spent = sum(float(row.get('cost_usd') or 0) or estimate for row in outcomes)
    return keepwarm_reload_value(facade, record) - spent
