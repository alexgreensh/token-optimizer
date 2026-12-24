"""Shared policy for the in-session and headless automatic warm-ups.

Explicit decision state machine (fail-closed):
  OFF                -> disabled by preference, env, consent, or $0 daily budget.
  TRIPPED            -> 7d net < 0 (>= TRIP_PINGS pings), a ping this session's cache missed, two
                        sessions' misses on this model in 7 days, or unreadable accounting.
  MODEL_OFF          -> no price card for this model, or it is listed in MODELS_OFF -> abstain.
  COLD_START         -> < 20 fully observed saving windows -> abstain (`no-history`).
  CALIBRATED_ABSTAIN -> calibrated Wilson-LCB return value < MARGIN * ping cost, or
                        causal 30-day self-replay not net positive -> abstain (`not-worth-it`).
  ELIGIBLE_PING      -> calibrated LCB clears margin, caps/budget/meters OK -> `ping` (`due`).
"""
import argparse
from collections import defaultdict, deque
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import stat
import tempfile
import uuid

from . import config_cache, keepwarm_budget, keepwarm_economics

MAX_PER_PAUSE = 2
MAX_PER_SESSION_DAY = 4
MAX_PER_DAY = 8
TRIP_PINGS = 5
MARGIN = 3
# A live ping sent 14 fresh tokens and got 4 back, ten times out of ten. The money reservation
# keeps its own worst case (keepwarm_budget.worst_case). Priced with that worst case here, no ping
# of a real month ever cleared the margin.
PING_FRESH_TOKENS = PING_REPLY_TOKENS = 100
# Models never pinged, whatever the settings say: exact ids, such as 'claude-opus-5-6'. Every other
# model with a price card is. This is the only list; the TypeScript side asks this file.
MODELS_OFF = ()
# Sessions whose pinged cache was written again on one model in 7 days before that model stops.
MODEL_MISSES = 2
# Share of the old prefix that resumes past the cache lifetime really rewrote
# (436 deduped resumes, 31 days: 0.736). The rest came back smaller.
REWRITE_SHARE = 0.73
DAY = 86400
BUCKETS = (3300, 6900, 10500)
CACHE_LIFETIME = 3600
MIN_CONTEXT = 100_000
OFF = ('0', 'false', 'off', 'no')
AUTO_SOURCES = ('claude-code-mod', 'keepwarm-headless')
PROOF_STOP = 'Automatic keep-warm stopped for this session: the warm-up did not read the cache.'
HEADLESS_STOP = 'Headless keep-warm stopped for this installation: a warm-up failed the cache proof.'


def _enabled(facade, env=None, heed_reset=True):
    return _chosen(facade, env, heed_reset) and keepwarm_budget.limit_known(facade)


def _chosen(facade, env=None, heed_reset=True):
    env = facade.os.environ if env is None else env
    preference = facade._read_config_flag('keepwarm_auto', None)
    if (preference is False or facade.keepwarm_consent() == 'declined'
            or facade._keepwarm_llm_ping_disabled(env)
            or not keepwarm_budget.settings_known(facade) or not keepwarm_budget.env_known(env, headless=False)
            or keepwarm_budget.daily_limit(facade) <= 0):
        return False
    return said_yes(facade) or (keepwarm_budget.unanswered(facade)
                                and keepwarm_budget.default_blocked(facade, heed_reset) is None)


def said_yes(facade):
    """A saved yes of either kind. The older one covered only the headless ping, which is off now."""
    return facade._read_config_flag('keepwarm_auto', None) is True or facade.keepwarm_consent() == 'enabled'


def _model_id(model):
    """The model's own id, without a context-window mark or a release date."""
    return re.sub(r'-20\d{6}$', '', str(model or '').strip().lower().split('[')[0])


def same_model(one, other):
    return _model_id(one) == _model_id(other)


def model_off(model):
    return _model_id(model) in MODELS_OFF


def stopped_models(rows, now):
    """Models whose pings missed the cache in MODEL_MISSES sessions within 7 days.

    A miss is a ping that wrote the cache itself, or the person's next request writing it again
    although the ping had kept it. A lost receipt says nothing about the model and is left out."""
    missed = defaultdict(set)
    for row in rows:
        wrote = row.get('status') == 'ok' and row.get('auto') is True and row.get('proof') is False
        if (wrote or row.get('missed') is True) and now - 7 * DAY <= float(row['ts']) <= now:
            missed[_model_id(row.get('model_id') or row.get('model'))].add(row.get('session_id'))
    return {model for model, sessions in missed.items() if len(sessions) >= MODEL_MISSES}


def _history_path(facade):
    return facade.SNAPSHOT_DIR / 'keepwarm_return_history.json'


def _calibration_path(facade):
    return facade.SNAPSHOT_DIR / 'keepwarm_calibration.json'


def _fsync_dir(directory):
    flags = os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0)
    try:
        fd = os.open(str(directory), flags)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _atomic_write_json(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix='.' + path.name + '-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(payload, stream, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
        _fsync_dir(path.parent)
    finally:
        Path(tmp).unlink(missing_ok=True)


def _read_history(facade):
    try:
        path = _history_path(facade)
        if path.is_symlink():
            return {}
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}


def _read_calibration(facade):
    """Read optional calibrated sidecar. Returns (dict|None, status).

    Absent -> (None, 'absent') for compatibility with v1 history snapshots.
    Present but symlink/corrupt/unreadable -> (None, 'unreadable') (fail closed).
    """
    path = _calibration_path(facade)
    try:
        if path.is_symlink():
            return None, 'unreadable'
        if not path.exists():
            return None, 'absent'
        data = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(data, dict):
            return None, 'unreadable'
        return data, 'ok'
    except (OSError, ValueError, RecursionError):
        return None, 'unreadable'


def write_calibration(facade, now, *, eligible_buckets, calibrated_rewrite_share,
                      causal_replay_positive):
    payload = {
        'schema_version': 2,
        'built_at': float(now),
        'eligible_buckets': eligible_buckets,
        'calibrated_rewrite_share': float(calibrated_rewrite_share),
        'causal_replay_positive': bool(causal_replay_positive),
    }
    _atomic_write_json(_calibration_path(facade), payload)
    return payload


def refresh_history(facade, now):
    path = _history_path(facade)
    source = keepwarm_economics.load_history(facade, None, True)['gap_sessions']
    sessions = source.sessions if isinstance(source, keepwarm_economics.GapHistory) else source
    last_month = keepwarm_economics.GapHistory(
        [[t for t in session if now - 30 * DAY <= t <= now] for session in sessions])
    buckets = {}
    for elapsed in BUCKETS:
        # Only returns strictly past CACHE_LIFETIME actually avoid a cold rewrite.
        at_risk, returned = last_month.counts(
            now, elapsed, CACHE_LIFETIME, min_return_after=max(elapsed, CACHE_LIFETIME))
        buckets[str(elapsed)] = {'at_risk': at_risk, 'returned': returned}
    output = {'built_at': now, 'buckets': buckets}
    _atomic_write_json(path, output)
    return output


def prune_markers(facade, now):
    removed = 0
    if not facade.SNAPSHOT_DIR.is_dir():
        return removed
    from itertools import chain
    from .keepwarm_rearm import state_lock
    with state_lock(facade.SNAPSHOT_DIR, 0) as held:
        if not held:
            return 0
        for path in chain(facade.SNAPSHOT_DIR.iterdir(), (facade.SNAPSHOT_DIR / 'kw2-ends').glob('kw2-ended-*')):
            if not path.name.startswith(('kw2-ended-', 'kw2-owner-', 'kw2-stop-')):
                continue
            try:
                info = path.lstat()
                if stat.S_ISREG(info.st_mode) and info.st_mtime < now - 14 * DAY:
                    path.unlink()
                    removed += 1
                    if removed == 200:
                        break
            except OSError:
                continue
    return removed


def on_savings_refresh(facade, summary):
    now = facade.time.time()
    if 0 <= now - _read_history(facade).get('built_at', 0) < DAY:
        return
    facade.SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)
    lock = facade.SNAPSHOT_DIR / '.keepwarm-history.lease'
    with facade.lease_lock(lock, acquire_timeout=0, cohort_throttle=False, reclaim_released=True) as held:
        if held and not 0 <= now - _read_history(facade).get('built_at', 0) < DAY:
            refresh_history(facade, now)
            prune_markers(facade, now)


def _caps(pause=0, session=0, day=0):
    return {'pause_left': max(0, MAX_PER_PAUSE - pause),
            'session_day_left': max(0, MAX_PER_SESSION_DAY - session),
            'day_left': max(0, MAX_PER_DAY - day)}


def _auto_rows(rows):
    return [row for row in rows if row.get('source') in AUTO_SOURCES
            and row.get('action') == 'warm' and row.get('auto') is True]


def accounting_error(exc):
    return 'ledger-locked' if getattr(exc, 'winerror', None) in (32, 33) else 'accounting-unavailable'


def retry_accounting_read(read, *args):
    """Windows share and byte-range conflicts can clear when another handle closes."""
    import time
    for attempt in range(3):
        try:
            return read(*args)
        except OSError as exc:
            if accounting_error(exc) != 'ledger-locked' or attempt == 2:
                raise
            time.sleep(.01)


def read_ledger(path, *, strict=True):
    """An absent ledger is empty. Spending requires a complete, readable ledger."""
    return retry_accounting_read(_read_ledger, path, strict)


def _read_ledger(path, strict):
    rows = []
    try:
        stream = open(path, encoding='utf-8', errors='strict' if strict else 'replace')
    except FileNotFoundError:
        if strict and os.path.islink(path):
            raise
        return []
    with stream:
        for line in stream:
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except ValueError:
                if strict:
                    raise
                continue
            if isinstance(row, dict):
                rows.append(row)
            elif strict:
                raise ValueError('invalid ledger row')
    return rows


def _attempt_id(row):
    return row.get('action_id') or row.get('attempt_key') or (row.get('session_id'), row.get('ts'))


def _cap_counts(rows, session_id, pause_start, now):
    cancelled = {_attempt_id(row) for row in rows if row.get('status') == 'cancelled'}
    attempts = {}
    for row in _auto_rows(rows):
        ident = _attempt_id(row)
        if ident in cancelled or row.get('status') not in ('firing', 'ok', 'error', 'timeout'):
            continue
        ts = float(row['ts'])
        if ident not in attempts or ts < attempts[ident][1]:
            attempts[ident] = (row.get('session_id'), ts)
    return _caps(
        sum(sid == session_id and pause_start <= ts <= now for sid, ts in attempts.values()),
        sum(sid == session_id and now - DAY <= ts <= now for sid, ts in attempts.values()),
        sum(now - DAY <= ts <= now for _, ts in attempts.values()),
    )


def _failed_attempts(rows, now, days, session_id=None):
    """Pings that missed: unproved themselves, or the return after them wrote the cache again."""
    missed = [row for row in rows if row.get('missed') is True]
    failed = [row for row in _auto_rows(rows) if row.get('proof') is False]
    return {row.get('pause_key') if row.get('missed') is True else _attempt_id(row) for row in missed + failed
            if now - days * DAY <= float(row['ts']) <= now
            and (session_id is None or row.get('session_id') == session_id)}


def _trip_reason(facade, now, summary=None):
    if facade.keepwarm_tripwire_mode() == 'off':
        return 'tripwire'
    if summary is None:
        summary = keepwarm_economics.verified_summary(facade, 7, now)
    if summary['pings'] >= TRIP_PINGS and summary['net_usd'] < 0:
        return 'tripwire'
    return None


def avoided_reload(facade, tokens, model):
    read = facade._get_model_cost(model, 0, 0, tokens, 0, per_request=True)
    write = facade._get_model_cost(model, 0, 0, 0, tokens, cache_create_1h=tokens,
                                   cache_create_5m=0, per_request=True)
    return write - read


def _priced_value(facade, tokens, model, *, worst_tokens=None):
    """Ping cost and expected avoided rewrite, both from the model's exact card."""
    if facade._is_priced_model(model):
        # What a ping really costs, with room. If the snapshot and live meter
        # differ, charge the larger read and credit the smaller.
        reads = max(tokens, worst_tokens or 0) * 21 // 20
        ping = facade._get_model_cost(model, PING_FRESH_TOKENS, PING_REPLY_TOKENS,
                                      reads, 0, per_request=True)
    else:
        ping = facade._keepwarm_ping_cost_est(tokens, model)
    return ping, avoided_reload(facade, tokens, model) * REWRITE_SHARE


def _probability(at_risk, returned):
    if type(at_risk) is not int or type(returned) is not int or at_risk < 20 or not 0 <= returned <= at_risk:
        return None
    return returned / (at_risk + 10)


LCB_BREAK_EVEN_MARGIN = 1.25


def _clears_calibrated_ev(at_risk, returned, probability, avoided, ping):
    """Require BOTH shrunk EV >= MARGIN * ping AND 95% Wilson LCB >= 1.25 * ping."""
    if probability is None or not (0 < MARGIN * ping <= probability * avoided):
        return False
    if type(at_risk) is int and type(returned) is int and at_risk >= 20 and 0 <= returned <= at_risk:
        lcb = keepwarm_economics.wilson_lower_bound(returned, at_risk)
        if lcb * avoided < LCB_BREAK_EVEN_MARGIN * ping:
            return False
    return True


def _bucket(elapsed):
    return min(BUCKETS, key=lambda bucket: abs(bucket - elapsed))


def decide(facade, session_id, context_tokens, idle_seconds, model, lifetime,
           five_hour_pct=None, week_pct=None, now=None, *, headless=False, env=None, rows=None, cwd=None, worst_tokens=None):
    """Read only local policy snapshots and the spend ledger. Fail closed."""
    out = {'action': 'stop', 'reason': 'error', 'p_return': 0.0, 'ping_cost_usd': 0.0,
           'avoided_usd': 0.0, 'caps': _caps()}

    def stop(reason):
        out['reason'] = reason
        return out

    try:
        now = facade.time.time() if now is None else now
        if headless:
            from . import keepwarm_safety
            reason = keepwarm_safety.headless_disabled(facade, env)
            if reason:
                return stop(reason)
        elif not _enabled(facade, env):
            return stop('off')
        trip = _trip_reason(facade, now)
        if trip:
            return stop(trip)
        if lifetime != CACHE_LIFETIME:
            return stop('lifetime')
        if context_tokens < MIN_CONTEXT:
            return stop('small')
        if not facade._is_priced_model(model):
            return stop('unpriced')
        if model_off(model):
            return stop('model-off')
        for pct in (five_hour_pct, week_pct):
            if pct is not None and (type(pct) not in (int, float) or not math.isfinite(pct) or pct < 0):
                return stop('meters-unknown')
        if ((five_hour_pct is not None and five_hour_pct >= 80)
                or (week_pct is not None and week_pct >= 90)):
            return stop('limits')
        # Claude Code reports only the windows an account has: some have no five-hour one.
        is_api = (five_hour_pct is None or week_pct is None) and facade.keepwarm_billing_mode(env=env) == 'api'
        if five_hour_pct is None and week_pct is None and not is_api:
            return stop('meters-unknown')
        if not math.isfinite(idle_seconds) or idle_seconds < 0:
            return out
        if rows is None:
            try:
                rows = read_ledger(facade._keepwarm_ledger_path())
            except (OSError, ValueError) as exc:
                return stop(accounting_error(exc))
        for row in _auto_rows(rows):
            stamp = float(row['ts'])
            if not math.isfinite(stamp) or stamp > now:
                return stop('accounting-unavailable')
        out['caps'] = _cap_counts(rows, session_id, now - idle_seconds, now)
        for key, reason in zip(out['caps'], ('cap-pause', 'cap-session', 'cap-day')):
            if not out['caps'][key]:
                return stop(reason)
        if _failed_attempts(rows, now, math.inf, session_id):
            return stop('failed-proof')
        if _model_id(model) in stopped_models(rows, now):
            return stop('model-stopped')
        history = _read_history(facade)
        if not 0 <= now - history.get('built_at', 0) <= 7 * DAY:
            return stop('no-history')
        bucket_key = str(_bucket(idle_seconds))
        counts = history.get('buckets', {}).get(bucket_key, {})
        at_risk, returned = counts.get('at_risk'), counts.get('returned')
        probability = _probability(at_risk, returned)
        if probability is None:
            return stop('no-history')
        rewrite_share = REWRITE_SHARE
        cal, cal_status = _read_calibration(facade)
        if cal_status == 'unreadable':
            return stop('no-history')
        eff_at_risk, eff_returned = at_risk, returned
        if cal_status == 'ok':
            cal_built = cal.get('built_at', -1)
            if not isinstance(cal_built, (int, float)) or isinstance(cal_built, bool) or not 0 <= now - cal_built <= 7 * DAY:
                return stop('no-history')
            if cal.get('causal_replay_positive') is not True:
                return stop('not-worth-it')
            elig_counts = (cal.get('eligible_buckets') or {}).get(bucket_key)
            if isinstance(elig_counts, dict):
                e_risk, e_ret = elig_counts.get('at_risk'), elig_counts.get('returned')
                elig_prob = _probability(e_risk, e_ret)
                if elig_prob is None:
                    return stop('no-history')
                if elig_prob < probability:
                    probability = elig_prob
                    eff_at_risk, eff_returned = e_risk, e_ret
            cal_share = cal.get('calibrated_rewrite_share')
            if isinstance(cal_share, (int, float)) and not isinstance(cal_share, bool) and math.isfinite(cal_share):
                rewrite_share = min(REWRITE_SHARE, max(0.0, float(cal_share)))
        ping, avoided = _priced_value(facade, context_tokens, model, worst_tokens=worst_tokens)
        if rewrite_share < REWRITE_SHARE:
            avoided = avoided * (rewrite_share / REWRITE_SHARE)
        if not all(math.isfinite(cost) and cost > 0 for cost in (ping, avoided)):
            return out
        out.update(p_return=probability, ping_cost_usd=ping, avoided_usd=avoided)
        if not _clears_calibrated_ev(eff_at_risk, eff_returned, probability, avoided, ping):
            return stop('not-worth-it')
        try:
            out['day_usd_left'] = keepwarm_budget.left(facade, rows, now)
        except (KeyError, ValueError, TypeError):
            return stop('accounting-unavailable')
        # Only a proven subscription with fresh meters pays no dollars. Everyone else must afford a miss.
        dollars = (is_api
                   or keepwarm_budget.bills_dollars(facade, facade.os.environ if env is None else env, cwd))
        out['dollars'] = bool(dollars)
        try:
            if dollars and keepwarm_budget.overrun(rows, now):
                return stop('cap-overrun')
        except (KeyError, ValueError, TypeError):
            return stop('accounting-unavailable')
        out['reserve_usd'] = keepwarm_budget.worst_case(facade, max(context_tokens, worst_tokens or 0), model) if dollars else ping
        if not math.isfinite(out['reserve_usd']) or out['reserve_usd'] <= 0 or max(ping, out['reserve_usd']) > out['day_usd_left']:
            return stop('cap-money')
        if dollars and keepwarm_budget.in_flight(rows, now):
            return stop('paid-in-flight')
        out['action'] = 'ping'
        return stop('due')
    except Exception:
        return stop('error')


def proof_ok(usage, context_tokens):
    if not isinstance(usage, dict) or type(context_tokens) is not int or context_tokens <= 0:
        return False
    read = usage.get('cache_read_input_tokens')
    write = usage.get('cache_creation_input_tokens')
    return (type(read) is int and type(write) is int and write >= 0
            and 100 * read >= 90 * context_tokens and 100 * write <= 5 * context_tokens)


def _mod_active(facade, now):
    cutoff = now - 30 * DAY
    if any(row.get('source') == 'claude-code-mod' and float(row['ts']) >= cutoff
           for row in facade._keepwarm_load_ledger_rows()):
        return True
    conn = facade._open_trends_db_readonly(timeout=0.2)
    try:
        date = datetime.fromtimestamp(cutoff, timezone.utc).isoformat()
        return conn.execute('SELECT 1 FROM mod_action_observations WHERE timestamp >= ? LIMIT 1',
                            (date,)).fetchone() is not None
    finally:
        conn.close()


def capped_forecast(facade, days, now, files=None, parse_fn=None):
    """Replay the same spacing, calibrated causal economics and rolling caps across all pauses."""
    cutoff = now - days * DAY
    if files is None:
        files = [path for path, _, _ in facade._find_all_jsonl_files(days)]
    parse = parse_fn or facade.parse_session_turns
    pauses, sessions, eligible_sessions, observed_rebuilds = [], [], [], []
    for path in files:
        entries = [(facade._keepwarm_iso_to_epoch(turn.get('timestamp')), turn) for turn in parse(path)]
        ordered = sorted(((ts, turn) for ts, turn in entries if ts is not None and cutoff <= ts <= now),
                         key=lambda pair: pair[0])
        sessions.append([ts for ts, _ in ordered])
        elig_times = []
        ttl = None
        for index, (start, turn) in enumerate(ordered):
            if turn.get('cache_creation_1h') or turn.get('cache_creation_5m'):
                ttl = '1h' if turn.get('cache_creation_1h', 0) > turn.get('cache_creation_5m', 0) else '5m'
            end = ordered[index + 1][0] if index + 1 < len(ordered) else None
            nxt_turn = ordered[index + 1][1] if index + 1 < len(ordered) else None
            model = turn.get('model')
            tokens = facade._turn_prefix_cached(turn)
            if (ttl != '1h' or tokens < MIN_CONTEXT or not facade._is_priced_model(model)
                    or model_off(model)):
                continue
            elig_times.append((start, end))
            if end is not None and end > start + CACHE_LIFETIME and nxt_turn is not None:
                nxt_cr = int(nxt_turn.get('cache_read') or 0)
                nxt_cw = int(nxt_turn.get('cache_creation_1h') or 0) + int(nxt_turn.get('cache_creation_5m') or 0)
                if nxt_cw == 0:
                    nxt_cw = int(nxt_turn.get('cache_creation') or 0)
                rebuilt = min(nxt_cw, max(0, tokens - nxt_cr))
                if rebuilt > 0 and tokens > 0:
                    observed_rebuilds.append((end, rebuilt / float(tokens)))
            for number, elapsed in enumerate(BUCKETS[:MAX_PER_PAUSE]):
                if start + elapsed <= now and (end is None or start + elapsed < end):
                    pauses.append((start + elapsed, str(path), start, number, model, tokens, end, nxt_turn))
        if elig_times:
            eligible_sessions.append(elig_times)
    history = keepwarm_economics.GapHistory(sessions)
    observed_rebuilds.sort(key=lambda pair: pair[0])
    global_pings, session_pings, paid = deque(), defaultdict(deque), deque()
    limit, dollars = keepwarm_budget.daily_limit(facade), keepwarm_budget.bills_dollars(facade, facade.os.environ)
    credited, first = set(), set()
    # Track closed causal pings: (window_close_ts, ping_cost, realized_saving)
    pending_outcomes = []
    closed_spend = closed_gross = 0.0
    closed_pings = 0
    spend = gross = 0.0
    pings = 0
    for at, sid, start, number, model, tokens, end, nxt_turn in sorted(pauses, key=lambda item: item[:4]):
        # Settle already-closed pings strictly before `at` (zero lookahead).
        still_open = []
        for close_ts, p_cost, p_saved in pending_outcomes:
            if close_ts <= at:
                closed_pings += 1
                closed_spend += p_cost
                closed_gross += p_saved
            else:
                still_open.append((close_ts, p_cost, p_saved))
        pending_outcomes = still_open
        if closed_pings >= TRIP_PINGS and closed_gross < closed_spend:
            continue
        pause = (sid, start)
        if number and pause not in first:
            continue
        for window in (global_pings, session_pings[sid]):
            while window and window[0] < at - DAY:
                window.popleft()
        if len(global_pings) >= MAX_PER_DAY or len(session_pings[sid]) >= MAX_PER_SESSION_DAY:
            continue
        elapsed_bucket = _bucket(at - start)
        min_after = max(elapsed_bucket, CACHE_LIFETIME)
        # Differences of cumulative counts limit the sample to the preceding window.
        recent = history.counts(at, elapsed_bucket, CACHE_LIFETIME, min_return_after=min_after)
        older = history.counts(at - 30 * DAY, elapsed_bucket, CACHE_LIFETIME, min_return_after=min_after)
        b_risk, b_ret = recent[0] - older[0], recent[1] - older[1]
        probability = _probability(b_risk, b_ret)
        causal_shares = [sh for ts_obs, sh in observed_rebuilds if at - 30 * DAY <= ts_obs <= at]
        share = keepwarm_economics.calibrated_rewrite_share(causal_shares, default_share=REWRITE_SHARE)
        ping, saved = _priced_value(facade, tokens, model)
        if share < REWRITE_SHARE:
            saved = saved * (share / REWRITE_SHARE)
        if not _clears_calibrated_ev(b_risk, b_ret, probability, saved, ping):
            continue
        while paid and paid[0][0] < at - DAY:
            paid.popleft()
        worst = max(ping, keepwarm_budget.worst_case(facade, tokens, model)) if dollars else ping
        if worst + sum(cost for _, cost in paid) > limit:
            continue
        paid.append((at, ping))
        global_pings.append(at)
        session_pings[sid].append(at)
        first.add(pause)
        spend += ping
        pings += 1
        realized = 0.0
        if end is not None and start + CACHE_LIFETIME < end <= at + CACHE_LIFETIME and pause not in credited:
            credited.add(pause)
            realized = saved
            gross += realized
        pending_outcomes.append((at + CACHE_LIFETIME, ping, realized))
    return {'available': True, 'positive': gross > spend, 'net_usd': gross - spend,
            'ping_cost_usd': spend, 'avoided_writes': len(credited), 'pings': pings}


def plan_item(facade):
    try:
        path = config_cache.approval_path(facade)
        choice = _choice_state(facade)
        # An unreadable limit or a reset stops pings, but neither is a reason to offer keep-warm again.
        if (_enabled(facade, heed_reset=False) or _chosen(facade, heed_reset=False)
                or not _mod_active(facade, facade.time.time())):
            return None
        estimate = facade.keepwarm_forecast(days=30, automatic=True)
        if not estimate.get('positive') or estimate['net_usd'] <= 0:
            return None
        return {'id': 'keepwarm_auto:on', 'kind': 'keepwarm_auto', 'config_path': path,
                'label': 'Keep big sessions warm while they are open (spends usage; at most 2 per pause, 8 per day, inside the daily limit)',
                'choice': choice, 'tokens_per_request': None, 'net_usd_month': estimate['net_usd'],
                'own_cost_usd_month': estimate['ping_cost_usd'],
                'basis': f"replay of your last 30 days: {estimate['avoided_writes']} returns within the hour, {estimate['pings']} pings",
                'undo': 'measure.py keepwarm-decide set off', 'default_selected': True}
    except Exception:
        return None


CHOICE_KEYS = ('keepwarm_auto', 'v5_keepwarm', 'keepwarm_consent')
MARK = 'keepwarm_choice'


def _state(cfg):
    return {key: [key in cfg, cfg.get(key)] for key in (*CHOICE_KEYS, MARK)}


def _choice_state(facade):
    """Each choice setting as [saved, value], from the user's own file only:
    a repository's value was never this person's to restore."""
    return _state(config_cache.read(facade.CONFIG_PATH, json))


def _choose(facade, change, mark=None, expected=None, expected_path=None):
    """The one way a choice is saved: one locked write, with a mark no other choice has.
    False when it did not land; Changed when the choice is no longer the expected one."""
    mark = mark or uuid.uuid4().hex

    def edit(cfg):
        config_cache.check_path(facade, expected_path)
        if expected is not None and _state(cfg) != expected:
            raise config_cache.Changed
        change(cfg)
        cfg[MARK] = mark
    facade._write_config_flag('keepwarm_auto', edit)
    return facade._read_config_flag(MARK, None) == mark


def _turn(facade, cfg, enabled):
    """The newest choice wins: 'on' clears a decline, 'off' clears a yes. 'asked' is neither."""
    def value(key):
        return cfg[key] if key in cfg else facade.project_config_value(key)
    if value('v5_keepwarm') is (not enabled):
        cfg.update(v5_keepwarm=None, keepwarm_consent='asked')
    elif value('keepwarm_consent') == ('declined' if enabled else 'enabled'):
        cfg['keepwarm_consent'] = 'asked'
    cfg['keepwarm_auto'] = enabled


def _set_flag(facade, enabled):
    if not _choose(facade, lambda cfg: _turn(facade, cfg, enabled)):
        raise OSError('Keep-warm preference could not be saved')


def disable(facade):
    return _choose(facade, lambda cfg: cfg.update(v5_keepwarm=False, keepwarm_auto=False))


def apply_item(facade, item, record=None, ident=None):
    if item.get('id') != 'keepwarm_auto:on':
        raise ValueError('Invalid keep-warm approval')
    before = item.get('choice') or _choice_state(facade)
    new = {key: value for key, (saved, value) in before.items() if saved}
    _turn(facade, new, True)
    new[MARK] = ident or uuid.uuid4().hex
    receipt = {'ok': True, 'before': before['keepwarm_auto'][1] or False, 'after': True,
               'settings': {'before': before, 'after': _state(new)}}
    if record is not None:
        record(receipt)
    if not _choose(facade, lambda cfg: cfg.update(new), new[MARK], before, item.get('config_path')):
        raise OSError('Keep-warm preference could not be saved')
    return receipt


def landed(facade, receipt):
    """Whether the config carries this approval. A config we cannot read may."""
    try:
        mark = json.loads(facade.CONFIG_PATH.read_text(encoding='utf-8')).get(MARK)
    except FileNotFoundError:
        return False
    except (OSError, ValueError, AttributeError):
        return True
    ident = receipt['settings']['after'].get(MARK, [False, None])[1]
    return ident is not None and mark in (ident, 'undone:' + ident)


def undo_item(facade, receipt):
    if receipt.get('ok') is not True:
        return False
    now, settings = _choice_state(facade), receipt.get('settings')
    if settings is None:
        # A receipt from before 5.13.86 records only the switch, and any marked choice is newer.
        if now['keepwarm_auto'][1] is not receipt.get('after') or now[MARK][0]:
            return False
        if receipt.get('before') is True:
            return True
        mark, after, before = None, now, {'keepwarm_auto': [True, False]}
    else:
        before, after = settings['before'], settings['after']
        if MARK not in after:
            return False
        mark = 'undone:' + after[MARK][1]
        if now[MARK] == [True, mark]:
            return True

    def restore(cfg):
        for key in CHOICE_KEYS:
            saved, value = before.get(key, now[key])
            # A saved null would hide a repository's false, so a setting never saved is removed.
            cfg.pop(key, None)
            if saved:
                cfg[key] = value
    try:
        if not _choose(facade, restore, mark, after, receipt.get('config_path')):
            raise OSError('Keep-warm preference could not be restored')
    except config_cache.Changed:
        return False
    return True


def health_block(facade):
    from . import keepwarm_safety
    cfg = {'state': 'off', 'reason': 'off', 'pings_7d': 0, 'proof_failed_7d': 0,
           'net_usd_7d': None, 'caps': _caps()}
    try:
        enabled = _enabled(facade)
        cfg['daily_limit_usd'] = keepwarm_budget.daily_limit(facade)
        headless = keepwarm_safety.headless_disabled(facade)
        cfg.update(state='on' if enabled else 'off', reason='enabled' if enabled else 'off',
                   headless_state='on' if headless is None else 'stopped' if headless == 'headless-proof' else 'off',
                   headless_reason=headless)
        now = facade.time.time()
        rows = facade._keepwarm_load_ledger_rows()
        summary = keepwarm_economics.verified_summary(facade, 7, now)
        cfg.update(pings_7d=summary['pings'], net_usd_7d=summary['net_usd'],
                   proof_failed_7d=len(_failed_attempts(rows, now, 7)), models_stopped=sorted(stopped_models(rows, now)),
                   caps=_cap_counts(rows, None, now, now),
                   spent_24h_usd=keepwarm_budget.spent(facade, rows, now))
        reason = _trip_reason(facade, now, summary)
        if reason:
            cfg.update(state='stopped' if enabled else 'off', reason=reason)
            if cfg['headless_state'] == 'on':
                cfg.update(headless_state='stopped', headless_reason=reason)
    except Exception:
        cfg.update(reason='accounting-unavailable', state='stopped' if cfg['state'] == 'on' else cfg['state'])
        if cfg.get('headless_state') == 'on':
            cfg.update(headless_state='stopped', headless_reason='accounting-unavailable')
    return cfg


def status_headline(facade, headline, keepwarm):
    """Preserve the status bar's existing display contract; the estimate shows at zero or above."""
    from . import keepwarm_safety

    stopped = keepwarm_safety.headless_disabled(facade) == 'headless-proof'
    has_activity = keepwarm and keepwarm.get('events')
    if not (stopped or has_activity):
        return None
    net = float(keepwarm['cost_saved_usd']) if has_activity else None
    amount = f"{'+' if net > 0 else ''}${max(0, net):.2f} est." if has_activity else ''  # never below zero
    short = 'Keep-warm stopped' if stopped else f"Keep-warm {amount}"
    note = HEADLESS_STOP if stopped else None
    if has_activity and stopped:
        short += f" {amount}"
    if headline.get('display'):
        headline['display'] = {**headline['display'],
                               'short': headline['display']['short'] + ' · ' + short,
                               'long': headline['display']['long'] + ' · ' + short}
    else:
        headline['display'] = {'kind': None, 'short': short, 'long': short, 'url': None}
    return note


def _parse_args(args):
    parser = argparse.ArgumentParser(
        prog='measure.py keepwarm-decide',
        epilog='set on | set off: the newest choice wins. set on clears an earlier '
               'decline; set off and keepwarm-disable clear an earlier yes. TOKEN_OPTIMIZER_KEEPWARM=off always wins. '
               'An environment variable is never a yes. With no choice saved, keep-warm is on inside the daily limit '
               'after its one-line notice was shown at a session start. '
               'set budget DOLLARS: the most it can spend per 24 hours on API billing (default %.2f, 0 is off). status: what is on.'
               % keepwarm_budget.DEFAULT_DAILY_USD)
    parser.add_argument('--session', required=True, dest='session_id')
    parser.add_argument('--context-tokens', type=int, required=True)
    parser.add_argument('--idle-seconds', type=float, required=True)
    parser.add_argument('--model', required=True)
    parser.add_argument('--lifetime', type=int, required=True)
    parser.add_argument('--five-hour-pct', type=float)
    parser.add_argument('--week-pct', type=float)
    parser.add_argument('--json', action='store_true', dest='as_json')
    return parser.parse_args(args)


def main(facade, args):
    if args in (['set', 'on'], ['set', 'off']):
        _set_flag(facade, args[1] == 'on')
        limit = keepwarm_budget.daily_limit(facade) if keepwarm_budget.limit_known(facade) else 0
        if args[1] == 'off':
            print('Automatic keep-warm is off.')
        elif not limit:
            print('Your yes is saved, but automatic keep-warm stays off: its daily limit is $0. '
                  'Raise it: measure.py keepwarm-decide set budget 1')
        else:
            print('Automatic keep-warm is on, while a session is open. Each ping spends plan limits or API credits '
                  f'(at most {MAX_PER_PAUSE} per pause, {MAX_PER_DAY} per 24 hours; API billing: ${limit:.2f} rolling 24-hour budget, checked before each ping; an in-flight reply can run past it, after which automatic pings pause for 24 hours). '
                  'Turn it off: measure.py keepwarm-decide set off')
    elif len(args) == 3 and args[:2] == ['set', 'budget']:
        return keepwarm_budget.set_limit(facade, args[2])
    elif args == ['reset-headless-proof']:
        from . import keepwarm_safety
        reason = keepwarm_safety.reset_headless_proof(facade)
        if reason:
            print(f'Headless keep-warm proof reset failed ({reason}).')
            return 1
        print('Headless keep-warm proof stop cleared.')
    elif args in (['status'], ['status', '--json']):
        result = health_block(facade)
        if '--json' in args:
            print(json.dumps(result))
        else:
            print(f"Automatic keep-warm is {result['state']} in session and {result.get('headless_state', 'unknown')} headless.")
            if 'notice-needed' in (result.get('headless_reason'), result['reason']):
                print('It starts after its one-line notice has been shown at a session start. Nothing pings before that. '
                      'Now: measure.py keepwarm-decide set on (an environment variable is not a yes)')
            if 'spent_24h_usd' in result:
                used = 100 * result['spent_24h_usd'] / result['daily_limit_usd'] if result['daily_limit_usd'] > 0 else 0
                print(f"Daily limit ${result['daily_limit_usd']:.2f}, {used:.0f}% used in the last 24 hours. "
                      'Change it: measure.py keepwarm-decide set budget DOLLARS (0 is off)')
            if result.get('headless_reason') == 'headless-proof':
                print(HEADLESS_STOP)
                print('Run measure.py keepwarm-decide reset-headless-proof to clear the installation stop.')
            print(f"Last 7 days: {result['pings_7d']} pings, {result['proof_failed_7d']} failed proofs.")
            if result.get('models_stopped'):
                print(f"Stopped for a week from their last misses: {', '.join(result['models_stopped'])}.")
            net = result['net_usd_7d']
            print(f"Estimated net at API rates: ${max(0, net):.2f}." if net is not None else 'Estimated net is unavailable.')
    elif len(args) == 2 and args[0] == 'watch':
        from . import keepwarm_safety
        return keepwarm_safety.continue_watch(facade, args[1])
    elif len(args) == 3 and args[0] == 'watch':
        from . import keepwarm_safety
        return keepwarm_safety.watch_terminal(facade, args[1], int(args[2]))
    elif args and args[0] == 'headless':
        from . import keepwarm_safety
        return keepwarm_safety.desktop_headless_main(facade, args[1:])
    else:
        values = vars(_parse_args(args))
        as_json = values.pop('as_json')
        # Count the returns that already happened first, or the tripwire sees only the spending.
        facade.keepwarm_detect_realized()
        result = decide(facade, **values)
        print(json.dumps(result) if as_json else f"{result['action']}: {result['reason']}")
    return 0
