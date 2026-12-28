"""Conservative return estimates from this installation's session history."""
from bisect import bisect_right
import hashlib
import json
import math
from . import report_work

# One-sided 95% normal quantile for Wilson lower confidence bound.
WILSON_Z_95 = 1.6448536269514722
DEFAULT_REWRITE_SHARE = 0.73
REWRITE_SHARE_PRIOR_MEAN = 0.45
REWRITE_SHARE_PRIOR_WEIGHT = 5.0


def feature_settings():
    return {'keepwarm': {'env_var': 'TOKEN_OPTIMIZER_KEEPWARM',
            'config_key': 'v5_keepwarm', 'default': True,
            'label': 'Keep-warm', 'what': 'Refreshes a paused session\'s cache before it expires. On inside a daily dollar limit, after a one-line notice.',
            'value': 'Each ping spends plan limits or API credits.', 'impact_pct': 0,
            'how': 'Turn off: measure.py keepwarm-decide set off. Daily limit: measure.py keepwarm-decide set budget DOLLARS.',
            'risk': 'A ping uses plan limits or API credits.', 'risk_level': 'low', 'recommended': False}}


def toggle(facade, enabled):
    """The dashboard has no switch; keepwarm-decide set is the only one."""
    return False


def price_key(facade, model):
    """The model's own row in the keep-warm price tables. `_keepwarm_model_norm` is only its family."""
    table = facade._KEEPWARM_INPUT_USD_PER_TOKEN
    key = facade._claude_price_key(model, table) if model else None
    return key if key in table else 'sonnet'


def token_prices(facade, model, prompt_tokens=0):
    """(input, cache read) in dollars per token for a prompt of this size: long prompts can have a dearer card."""
    key = price_key(facade, model)
    if prompt_tokens > facade.ANTHROPIC_LONG_CONTEXT_INPUT_THRESHOLD:
        dearer = facade.PRICING_TIERS["anthropic"].get("claude_models_lc", {}).get(key)
        if dearer:
            return dearer["input"] / 1_000_000, dearer["cache_read"] / 1_000_000
    return facade._KEEPWARM_INPUT_USD_PER_TOKEN[key], facade._KEEPWARM_CACHE_READ_USD_PER_TOKEN[key]


def wilson_lower_bound(successes, trials, z=WILSON_Z_95):
    """One-sided Wilson lower confidence bound for a binomial proportion.

    Fails closed (0.0) on invalid inputs or zero trials.
    """
    if (type(successes) is not int or type(trials) is not int or trials <= 0
            or not 0 <= successes <= trials or not isinstance(z, (int, float))
            or isinstance(z, bool) or not math.isfinite(z) or z < 0):
        return 0.0
    p = successes / float(trials)
    z2 = z * z
    n = float(trials)
    denom = 1.0 + z2 / n
    center = p + z2 / (2.0 * n)
    radius = z * math.sqrt((p * (1.0 - p) / n) + (z2 / (4.0 * n * n)))
    return max(0.0, (center - radius) / denom)


def calibrated_return_probability(at_risk, returned, minimum=20, prior=10, z=WILSON_Z_95):
    """Conservative causal return probability: min(Laplace-shrunk, Wilson LCB).

    Returns None when history is missing, invalid, or below `minimum` fully
    observed windows (cold start -> abstain).
    """
    if (type(at_risk) is not int or type(returned) is not int
            or at_risk < minimum or not 0 <= returned <= at_risk):
        return None
    shrunk = returned / float(at_risk + prior)
    lcb = wilson_lower_bound(returned, at_risk, z=z)
    return min(shrunk, lcb)


def calibrated_rewrite_share(observed_shares, *, default_share=DEFAULT_REWRITE_SHARE,
                             prior_mean=REWRITE_SHARE_PRIOR_MEAN,
                             prior_weight=REWRITE_SHARE_PRIOR_WEIGHT):
    """Conservatively shrunk rewrite share from past closed cold rebuilds, capped at default."""
    valid = [
        min(1.0, max(0.0, float(v)))
        for v in (observed_shares or ())
        if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
    ]
    if not valid:
        return default_share
    shrunk = (sum(valid) + prior_weight * prior_mean) / (len(valid) + prior_weight)
    return min(default_share, max(0.0, shrunk))


class GapHistory:
    """Index fully observed windows so replays do not rescan all transcripts."""

    def __init__(self, sessions):
        self.sessions = sessions
        self.index = {}

    def counts(self, now, elapsed, horizon, min_return_after=None):
        min_after = elapsed if min_return_after is None else max(elapsed, min_return_after)
        key = (elapsed, horizon, min_after)
        if key not in self.index:
            at_risk, returned = [], []
            for session in self.sessions:
                times = sorted(t for t in session if isinstance(t, (int, float)))
                for index, start in enumerate(times):
                    end = times[index + 1] if index + 1 < len(times) else None
                    if end is not None and end <= start + elapsed:
                        continue
                    cutoff = start + elapsed + horizon
                    at_risk.append(cutoff)
                    if end is not None and start + min_after < end <= cutoff:
                        returned.append(cutoff)
            self.index[key] = (sorted(at_risk), sorted(returned))
        at_risk, returned = self.index[key]
        return bisect_right(at_risk, now), bisect_right(returned, now)


def return_probability(sessions, now, elapsed, horizon, minimum=20, prior=10,
                       *, min_return_after=None):
    """Estimate returns in the cover window for pauses surviving to elapsed.

    Each session is an ordered sequence of turn timestamps. A terminal pause is
    counted as no return once its whole observation window has elapsed. Windows
    not yet fully observed are excluded, avoiding look-ahead and censor bias.
    When `min_return_after` is supplied (e.g. `max(elapsed, 3600)` for 1h TTL),
    returns before cache expiry do not count as avoided rebuilds.
    Ten prior no-return observations shrink small samples; cold starts return 0.
    """
    if elapsed < 0 or horizon <= 0:
        return 0.0
    min_after = elapsed if min_return_after is None else max(elapsed, min_return_after)
    if isinstance(sessions, GapHistory):
        candidates, successes = sessions.counts(now, elapsed, horizon, min_return_after=min_after)
        return successes / (candidates + prior) if candidates >= minimum else 0.0
    candidates = successes = 0
    for session in sessions:
        times = sorted(t for t in session if isinstance(t, (int, float)) and t <= now)
        for index, start in enumerate(times):
            end = times[index + 1] if index + 1 < len(times) else None
            cutoff = start + elapsed + horizon
            if cutoff > now or (end is not None and end <= start + elapsed):
                continue
            candidates += 1
            if end is not None and start + min_after < end <= cutoff:
                successes += 1
    if candidates < minimum:
        return 0.0
    return successes / (candidates + prior)


def decision(history, now, elapsed, ttl_kind, since, reload_value, ping_cost, phase):
    ttl = 3600 if ttl_kind == '1h' else 300
    cover = max(0, ttl - since) + ttl
    probability = return_probability((history or {}).get('gap_sessions', []),
                                     float(now), elapsed, cover)
    if probability * reload_value <= 10 * ping_cost:
        return {'action': 'stop', 'reason': 'insufficient-return-value', 'phase': phase}
    return {'action': 'ping', 'reason': 'due', 'phase': phase}


def load_history(facade, supplied, records):
    """Read local main-session transcripts only when an active tick needs them."""
    if supplied is not None or not records:
        return supplied
    return _history(facade)


@report_work.guarded
def _history(facade):
    sessions = []
    try:
        paths = facade._find_all_jsonl_files(30)
        for path, _, _ in paths:
            turns = facade.parse_session_turns(path)
            times = [facade._keepwarm_iso_to_epoch(t.get('timestamp')) for t in turns]
            sessions.append([t for t in times if t is not None])
    except (OSError, ValueError, TypeError, KeyError):
        return {'gap_sessions': []}
    return {'gap_sessions': GapHistory(sessions)}


def with_gaps(stats, sessions):
    return dict(stats, gap_sessions=sessions or [])


def gate_reason(facade):
    try:
        summary = verified_summary(facade, 30, facade.time.time())
        if summary['pings'] and summary['net_usd'] < 0:
            return 'negative-net'
        return 'live-resume-unverified'
    except Exception:
        return 'accounting-unavailable'


def verified_summary(facade, days, now):
    try:
        conn = facade._open_trends_db_readonly(timeout=0.15)
        try:
            keys = {row[0] for row in conn.execute(
                "SELECT pause_key FROM savings_events WHERE event_type = 'keepwarm_estimated' AND pause_key IS NOT NULL")}
        finally:
            conn.close()
    except Exception:
        keys = set()  # Missing proof denies credit but cannot erase paid pings.
    rows = [row for row in facade._keepwarm_load_ledger_rows()
            if row.get('status') != 'realized' or row.get('pause_key') in keys]
    return facade.keepwarm_spend_summary(days=days, now=now, rows=rows)


def manual_count(rows, start):
    attempts, cancelled = set(), set()
    for row in rows:
        try:
            if (row.get('source') == 'claude-code-mod' and row.get('action') == 'warm' and row.get('auto') is not True and
                    row.get('status') in ('firing', 'ok', 'cancelled') and float(row.get('ts', 0)) >= start):
                (cancelled if row.get('status') == 'cancelled' else attempts).add(row.get('action_id'))
        except (TypeError, ValueError):
            continue
    attempts.discard(None)
    return len(attempts - cancelled)


def headline_pool(facade, cutoff):
    """Use the spend ledger, including pings that never led to a return."""
    now = facade.time.time()
    start = facade._keepwarm_iso_to_epoch(cutoff)
    if start is None:
        return None
    try:
        if hasattr(facade, "keepwarm_detect_realized"):
            facade.keepwarm_detect_realized(now=now)
    except Exception:
        pass
    try:
        summary = verified_summary(facade, max(0, now - start) / 86400, now)
    except (OSError, ValueError, TypeError, AttributeError):
        return None
    if not summary['pings'] and not summary['realized_count']:
        return None
    out = {'label': 'Keep-warm net', 'events': summary['pings'] + summary['realized_count'],
           'tokens_saved': 0, 'cost_saved_usd': summary['net_usd'],
           'net_usd': summary['net_usd'], 'pings': summary['pings'],
           'realized_count': summary['realized_count'],
           'manual_pings': manual_count(facade._keepwarm_load_ledger_rows(), start)}
    for key in ('realized_usd', 'spend_usd', 'loss_count'):
        if key in summary:
            out[key] = summary[key]
    return out


def claim_outcome(outcomes, firing_time):
    """Match each completed ping to at most one reserved attempt."""
    for index, outcome_time in enumerate(outcomes):
        if outcome_time >= firing_time - 0.001:
            outcomes.pop(index)
            return True
    return False


def attempt_key(record):
    try:
        session, armed = str(record['session_id']), float(record['ts'])
        attempts = record.get('pings_fired') or []
        if not session or armed <= 0 or not isinstance(attempts, list):
            return None
        raw = json.dumps([session, armed, len(attempts)], separators=(',', ':')).encode()
        return hashlib.sha256(raw).hexdigest()
    except (KeyError, TypeError, ValueError, OverflowError):
        return None


def already_attempted(rows, key):
    return not key or any(row.get('status') == 'firing' and row.get('attempt_key') == key
                          for row in rows)


def reconcile_while_paused(facade, reason, now, dry_run):
    if reason in ('negative-net', 'kill-switch', 'settings-disabled', 'consent-declined',
                  'tripwire-off', 'live-resume-unverified', 'accounting-unavailable') and not dry_run:
        try:
            facade.keepwarm_detect_realized(now=now)
        except Exception:
            pass


def transcript_changed(record):
    try:
        from pathlib import Path
        from . import keepwarm_safety
        path = Path(record['transcript_path'])
        stat = path.stat()
        if 'terminal_turn' in record:
            return keepwarm_safety.terminal_turn(path) != record['terminal_turn']
        return stat.st_size != int(record['byte_size']) or stat.st_mtime != float(record['transcript_mtime'])
    except (KeyError, TypeError, ValueError, OSError):
        return False
