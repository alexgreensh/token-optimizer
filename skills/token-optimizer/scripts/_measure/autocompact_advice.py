"""Lane B: compact-window advice."""
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
import os
import statistics
import json
import hashlib
import re
import sys
import time

from . import earlier_compaction, limit_units, transcript_stream

LABEL = 'Earlier auto-compact'


def print_savings_line(summary, cents, period, money):
    pool = summary.get('autocompact_window_estimated') or {}
    value = cents.get('autocompact_window_estimated', 0)
    if pool.get('events') and value < 0:
        print('  i  est. {}: no saving in this period, already in the total'.format(LABEL))
    elif pool.get('events'):
        print('  + est. {}: ~${}{} [estimated]'.format(LABEL, money(value), period))


def _recent_sessions(facade, include_paths=False, days=30, wanted=None):
    """Read deduplicated per-request usage and compaction boundaries, off hook paths.

    With `wanted`, every session it accepts is read, also those a script started: they
    compact at the same window, often at a loss, so the booking must not leave them out."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).replace(tzinfo=None)
    conn = facade._open_trends_db_readonly(timeout=1.0)
    try:
        paths = conn.execute('SELECT DISTINCT jsonl_path FROM session_log WHERE COALESCE(last_activity_day,date) >= ? AND (? OR COALESCE(is_sidechain,0)=0)',
                             (cutoff.date().isoformat(), wanted is not None)).fetchall()
    finally:
        conn.close()
    from . import report_work
    sessions = []
    seen = set()
    for (path,) in paths:
        if not path or wanted is not None and not wanted(path):
            continue
        turns = []
        for turn in facade.parse_session_turns(path):
            try:
                stamp = datetime.fromisoformat(turn['timestamp'].replace('Z', '+00:00'))
                stamp = stamp.astimezone(timezone.utc).replace(tzinfo=None) if stamp.tzinfo else stamp
            except (KeyError, ValueError, AttributeError):
                continue
            if stamp < cutoff:
                continue
            request_id = turn.get('request_id')
            if request_id and request_id in seen:
                continue
            if request_id:
                seen.add(request_id)
            turns.append(dict(turn, stamp=stamp, context=sum(max(0, int(turn.get(k) or 0)) for k in ('input_tokens', 'cache_read', 'cache_creation'))))
        if turns:
            boundaries = report_work.cached('auto-compact-stops', path,
                                            lambda: list(facade._counted_walk_transcript(path)[1]),
                                            extra=COMPACTION_FORMULA)
            boundaries = [boundary for boundary in boundaries if boundary >= cutoff]
            sessions.append((turns, boundaries, path) if include_paths else (turns, boundaries))
    return sessions


def _utc_naive(value):
    stamp = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    return stamp.astimezone(timezone.utc).replace(tzinfo=None) if stamp.tzinfo else stamp


def _summary_chars(line):
    try:
        content = json.loads(line)['message']['content']
        return len(content) if isinstance(content, str) else sum(len(part.get('text') or '') for part in content)
    except (ValueError, TypeError, AttributeError, KeyError):
        return 0


def _automatic_boundaries(path):
    found = []
    with transcript_stream.open_transcript(path) as stream:
        for line in stream:
            if found and '"isCompactSummary":true' in line and not found[-1]['summary_chars']:
                found[-1]['summary_chars'] = _summary_chars(line)
                continue
            if 'compact_boundary' not in line:
                continue
            try:
                row = json.loads(line)
                meta = row.get('compactMetadata') or {}
                if (row.get('type') != 'system' or row.get('subtype') != 'compact_boundary'
                        or row.get('isSidechain') or meta.get('trigger') != 'auto'):
                    continue
                found.append({'stamp': _utc_naive(row['timestamp']), 'before': int(meta['preTokens']),
                              'after': int(meta['postTokens']) if meta.get('postTokens') is not None else None,
                              'boundary_id': str(row.get('uuid') or ''), 'summary_chars': 0})
            except (ValueError, TypeError, AttributeError, KeyError):
                continue
    return found


# Receipts from before Claude Code 2.1.334 name its old default as the window that
# was replaced. Today it compacts at the new default by itself: a window at or above
# that changes nothing, and a smaller one is measured against the new default.
OLD_DEFAULT_WINDOW = 967000
# Reused results belong to the exact code that made them, so a changed charge
# or rule can never leave an old amount behind.
COMPACTION_FORMULA = hashlib.sha256(b''.join(
    Path(source).read_bytes() for source in (__file__, earlier_compaction.__file__))).hexdigest()


def _applications(facade, rows=None):
    from . import apply_safe
    rows = apply_safe._receipts(facade) if rows is None else rows
    settings, _ = facade._read_settings_json()
    if (os.environ.get('CLAUDE_AUTOCOMPACT_PCT_OVERRIDE') is not None or
            (settings.get('env') or {}).get('CLAUDE_AUTOCOMPACT_PCT_OVERRIDE') is not None):
        return []
    applications = []
    from_env = earlier_compaction.env_value(facade, settings)
    for receipt in rows:
        if receipt.get('status') != 'complete':
            continue
        for item in receipt.get('items', []):
            if item.get('kind') != 'autocompact_window' or not item.get('ok'):
                continue
            try:
                start = datetime.fromisoformat(item.get('applied_at') or receipt['ts']).astimezone(timezone.utc).replace(tzinfo=None)
                window, previous = int(item['after']), int(item['previous_window'])
                if previous == OLD_DEFAULT_WINDOW:
                    previous = facade._COMPACT_WINDOW_1M_DEFAULT
                    if window >= previous:
                        continue
                setting = item.get('setting') or {}
                setting_model = setting.get('model')
                model = item.get('main_model')
                if (setting.get('place') == 'env') != (from_env is not None):
                    continue  # the environment beats the settings file, so only its own receipt counts
                current = from_env if from_env is not None else ((settings.get('modelSettings') or {}).get(setting_model) or {}).get('autoCompactWindow') if setting_model else settings.get('autoCompactWindow')
                undos = [r for r in rows if r.get('undo_of') == receipt.get('receipt_id') and
                         any(i.get('id') == item['id'] and i.get('ok') for i in r.get('items', []))]
                end = min((datetime.fromisoformat(r['ts']).astimezone(timezone.utc).replace(tzinfo=None) for r in undos), default=None)
                if end is None and current != window:
                    continue
                by_hand = bool(setting.get('before_exists')) and item.get('before') == previous
                applications.append({'start': start, 'end': end, 'window': window, 'previous_window': previous,
                                     'old_fires_at': earlier_compaction.fires_at(previous, by_hand),
                                     'receipt_id': receipt['receipt_id'], 'model': model})
            except (ValueError, TypeError, KeyError, AttributeError):
                continue
    return applications


def _manual_overlap(conn, sid, session_uuid, boundary_id):
    """Do not stack an estimate with an existing manual compaction receipt."""
    rows = conn.execute("SELECT detail FROM compression_events WHERE (session_id=? OR session_uuid=?) "
                        "AND feature IN ('mod_clean','mod_clean_first') UNION ALL "
                        "SELECT detail FROM savings_events WHERE (session_id=? OR session_uuid=?) "
                        "AND event_type='mod_compaction_cost'", (sid, session_uuid, sid, session_uuid)).fetchall()
    for (detail,) in rows:
        match = re.search(r'compaction_id=([A-Za-z0-9._-]+)', detail or '')
        if not match or not boundary_id or match.group(1) == boundary_id:
            return True
    return False


def _store(conn, sid, session_uuid, event, estimate, old, model):
    """One signed row per compaction. True when it is new; read back before the commit."""
    detail = json.dumps({'basis': estimate.get('basis', 'estimate from measured costs'), 'compaction_id': event['boundary_id'],
                         'net_limit_units': estimate['net_limit_units'], 'own_cost_usd': estimate['own_cost_usd'],
                         'continuation_turns': estimate['turns'], 'receipt_id': event['receipt_id']}, sort_keys=True)
    want = (int(estimate['tokens_saved']), estimate['cost_saved_usd'], detail)
    if old is not None:
        conn.execute("UPDATE savings_events SET tokens_saved=?,cost_saved_usd=?,detail=? WHERE id=? AND event_type='autocompact_window_estimated' "
                     "AND (tokens_saved<>? OR cost_saved_usd<>? OR detail<>?)", (*want, old, *want))
        event_id = old
    else:
        stamp = event['stamp'].replace(tzinfo=timezone.utc).astimezone().replace(tzinfo=None).isoformat()
        event_id = conn.execute('INSERT INTO savings_events(timestamp,event_type,tokens_saved,cost_saved_usd,session_id,session_uuid,detail,model,unjoinable) VALUES(?,?,?,?,?,?,?,?,?)',
                                (stamp, 'autocompact_window_estimated', want[0], want[1], sid, session_uuid, detail, model, 0)).lastrowid
        conn.execute('INSERT INTO autocompact_receipts VALUES(?,?,?)', (session_uuid, event['boundary_id'], event_id))
    row = conn.execute('SELECT tokens_saved,cost_saved_usd,detail FROM savings_events WHERE id=?', (event_id,)).fetchone()
    if row is not None and row != want or row is None and old is None:
        raise ValueError('booking not verified')
    return old is None


def _counted(facade, conn, applications, owners):
    """(session id, session uuid, event, estimate) for each compaction the new windows started."""
    from . import report_work

    def compactions(path):
        try:
            return report_work.cached('auto-compact-sizes', path, lambda: _automatic_boundaries(path),
                                      extra=COMPACTION_FORMULA)
        except OSError:
            return []
    days = max(30, (datetime.now(timezone.utc).replace(tzinfo=None) - min(a['start'] for a in applications)).days + 1)
    windows = {a['window'] for a in applications}
    # Reading every request is the slow part, so only sessions the new window compacted are read.
    sessions = _recent_sessions(facade, include_paths=True, days=days, wanted=lambda path: any(
        earlier_compaction.by_window(event['before'], window) for event in compactions(path) for window in windows))
    for turns, all_boundaries, path in sessions:
        sid = facade.Path(path).stem
        session_uuid, unjoinable = facade._extract_session_uuid(sid)
        if not session_uuid or unjoinable or not all_boundaries:
            continue
        events = []
        for event in compactions(path):
            event = dict(event, boundary_id=event['boundary_id'] or hashlib.sha256((sid + event['stamp'].isoformat() + str(event['before'])).encode()).hexdigest())
            active = [a for a in applications if a['start'] <= event['stamp'] and (a['end'] is None or event['stamp'] < a['end'])]
            if owners.get(event['boundary_id'], session_uuid) != session_uuid:
                continue
            prior = next((t for t in reversed(turns) if t['context'] and t['stamp'] <= event['stamp']), None)
            active = [a for a in active if prior and a['model'] in (None, prior.get('model'))]
            if not active:
                continue
            application = max(active, key=lambda item: item['start'])
            old_fires_at = application.get('old_fires_at') or earlier_compaction.fires_at(application['previous_window'])
            if not earlier_compaction.by_window(event['before'], application['window']) or event['before'] >= old_fires_at:
                continue
            event.update(old_fires_at=old_fires_at, receipt_id=application['receipt_id'], model=prior.get('model'))
            if not _manual_overlap(conn, sid, session_uuid, event['boundary_id']):
                events.append(event)
            elif event['boundary_id'] in owners:
                yield sid, session_uuid, event, {'tokens_saved': 0, 'cost_saved_usd': 0.0, 'net_limit_units': 0, 'own_cost_usd': 0.0,
                                                 'turns': 0, 'basis': 'voided: manual compaction receipt'}
        # The walk that finds every compaction, manual ones too, reports whole seconds.
        counted = {event['stamp'].replace(microsecond=0) for event in events}
        if not events:
            continue
        stops = [stop for stop in all_boundaries if stop.replace(microsecond=0) not in counted]
        # Cross-session request deduplication and receipt edits can change the
        # replay inputs even when this transcript's fingerprint stays the same.
        inputs = json.dumps((turns, events, stops), default=str, sort_keys=True)
        replay_key = (COMPACTION_FORMULA, hashlib.sha256(inputs.encode()).hexdigest())
        found = report_work.cached('auto-compact-replay', path,
                                   lambda: earlier_compaction.replay(facade, turns, events, stops),
                                   extra=replay_key, priced=True)
        for event in events:
            if event['boundary_id'] in found:
                owners.setdefault(event['boundary_id'], session_uuid)
                yield sid, session_uuid, event, found[event['boundary_id']]


def preview_usd(facade, receipt):
    """What this receipt would book today. Writes nothing."""
    conn = facade._open_trends_db_readonly(timeout=1.0)
    try:
        applications = _applications(facade, [receipt])
        return sum(row[3]['cost_saved_usd'] for row in _counted(facade, conn, applications, {})) if applications else 0.0
    finally:
        conn.close()


def refresh_bookings(facade):
    """Book observed automatic boundaries on an explicit report or dashboard path."""
    applications = _applications(facade)
    if not applications:
        return 0
    conn = facade._init_trends_db()
    booked = 0
    try:
        conn.execute('CREATE TABLE IF NOT EXISTS autocompact_receipts '
                     '(session_uuid TEXT NOT NULL, boundary_id TEXT NOT NULL, event_id INTEGER NOT NULL, '
                     'PRIMARY KEY(session_uuid,boundary_id))')
        conn.commit()
        # A copied session repeats the compactions of the original under a new id.
        owners = {boundary: owner for owner, boundary in conn.execute('SELECT session_uuid,boundary_id FROM autocompact_receipts')}
        rows = list(_counted(facade, conn, applications, owners))
        conn.execute('BEGIN IMMEDIATE')
        try:
            for sid, session_uuid, event, estimate in rows:
                old = conn.execute('SELECT event_id FROM autocompact_receipts WHERE session_uuid=? AND boundary_id=?', (session_uuid, event['boundary_id'])).fetchone()
                booked += _store(conn, sid, session_uuid, event, estimate, old and old[0], event['model'])
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    finally:
        conn.close()
    return booked


_last_refresh = 0.0


def refresh_if_allowed(facade, explicit=False):
    """Never walk transcripts from hooks; refresh only reports and page builds."""
    from . import report_work
    global _last_refresh
    if not explicit and report_work.building() != 'generate_standalone_dashboard':
        return
    if time.monotonic() - _last_refresh < 60:
        return True
    try:
        refresh_bookings(facade)
    except Exception:
        return False
    _last_refresh = time.monotonic()
    return True


def _median_compaction_cost(facade):
    cutoff = (datetime.now() - timedelta(days=30)).isoformat()
    conn = facade._open_trends_db_readonly(timeout=1.0)
    try:
        costs = [abs(float(row[0])) for row in conn.execute(
            "SELECT cost_saved_usd FROM savings_events WHERE event_type='mod_compaction_cost' AND timestamp >= ? AND cost_saved_usd < 0", (cutoff,))]
    finally:
        conn.close()
    return statistics.median(costs) if costs else None


# Token Optimizer's recommended compact window for 1M-context models: past
# about 300K tokens every turn re-reads a long history for little extra recall.
# Claude Code's own default since 2.1.334, so only a larger window gets the offer.
# On top of it a 300K window came out ahead on one person's sessions (a replay), but
# more sessions lose than win and its effect on answers is not tested, so it is not offered.
RECOMMENDED_WINDOW = 400000
_SUMMARY_TOKENS = 20000


def _env_window(settings):
    """(set in the settings file's env block, set somewhere else that wins over it)."""
    name = earlier_compaction.ENV_NAME
    env = settings.get('env') if isinstance(settings, dict) else None
    saved = env.get(name) if isinstance(env, dict) else None
    here = os.environ.get(name)
    return saved is not None, here is not None and (saved is None or str(here) != str(saved))


def recommend(facade):
    """Recommend only when observed history and exact pricing support a net gain."""
    if getattr(facade, '_is_foreign_runtime', lambda: False)():
        return None
    if os.environ.get('CLAUDE_AUTOCOMPACT_PCT_OVERRIDE') is not None:
        return {'blocked': 'env', 'text': 'The existing percentage override changes the effective compact window.'}
    try:
        settings, _ = facade._read_settings_json()
        in_env, theirs = _env_window(settings)
        if theirs:
            return {'blocked': 'env', 'text': 'CLAUDE_CODE_AUTO_COMPACT_WINDOW is set outside your settings file, for example in your shell. '
                                              'It controls the compact window, and Token Optimizer leaves it alone.'}
        sessions = _recent_sessions(facade)
        models = Counter(t.get('model') for turns, _ in sessions for t in turns if t.get('model'))
        if not models:
            return None
        model = models.most_common(1)[0][0]
        if facade._context_window_for_model_str(model) != 1000000:
            return None
        sessions = [([turn for turn in turns if turn.get('model') == model], boundaries)
                    for turns, boundaries in sessions]
        sessions = [(turns, boundaries) for turns, boundaries in sessions if turns]
        if (settings.get('env') or {}).get('CLAUDE_AUTOCOMPACT_PCT_OVERRIDE') is not None:
            return {'blocked': 'env', 'text': 'The existing percentage override changes the effective compact window.'}
        current, _ = facade.effective_compact_window(model, env=os.environ, settings=settings)
        if current <= RECOMMENDED_WINDOW:
            return None
        peaks = [max(t['context'] for t in turns) for turns, _ in sessions]
        if sum(peak >= RECOMMENDED_WINDOW for peak in peaks) < 20:
            return None
        target = RECOMMENDED_WINDOW
        gross = 0.0
        crossings = 0
        happened = 0
        for turns, boundaries in sessions:
            previous = 0
            boundary_index = 0
            for turn in turns:
                while boundary_index < len(boundaries) and boundaries[boundary_index] <= turn['stamp']:
                    previous = 0
                    boundary_index += 1
                context = turn['context']
                if previous < target <= context:
                    crossings += 1
                previous = context
                if context > target:
                    card = limit_units._resolve_card(facade, turn.get('model'), per_request=True, full_input=context)
                    if not card or card.get('cache_read') is None:
                        return None
                    gross += (context - target) * card['cache_read'] / 1000000
            for boundary in boundaries:
                before = [t for t in turns if t['stamp'] <= boundary]
                if before:
                    happened += 1
        extra = max(0, crossings - happened)
        card = limit_units._resolve_card(facade, model, per_request=True, full_input=target)
        cost = _median_compaction_cost(facade) if extra else 0
        if cost is None and card and card.get('cache_read') is not None and card.get('output') is not None:
            # No measured compactions yet: price one summary call instead of
            # dropping the advice. Reads the context once, writes ~20K tokens.
            cost = (target * card['cache_read'] + _SUMMARY_TOKENS * card['output']) / 1000000
        write_rate = card.get('cache_write_1h', card.get('input') * 2 if card.get('input') is not None else None) if card else None
        if write_rate is None or cost is None:
            return None
        own_cost = extra * (cost + target * .15 * write_rate / 1000000)
        net = gross - own_cost
        if net <= 0:
            return None
        per_model = not in_env and 'autoCompactWindow' in ((settings.get('modelSettings') or {}).get(model) or {})
        return {**({'in_env': True} if in_env else {}), 'model': model, 'target': target, 'current': current, 'gross_usd_month': gross,
                'own_cost_usd_month': own_cost, 'net_usd_month': net, 'per_model': per_model,
                'text': 'Compacting earlier keeps less history in context. Token Optimizer saves a checkpoint before each compaction.'}
    except Exception:
        return None


def plan_item(facade, advice=None):
    if advice is None:
        advice = recommend(facade)
    if not advice or advice.get('blocked'):
        return None
    return dict(advice, id='autocompact_window', kind='autocompact_window',
                label='Compact at 400K (recommended)' + (' for ' + advice['model'] if advice['per_model'] else ''),
                tokens_per_request=0, basis=advice['text'], default_selected=True,
                undo='measure.py apply-safe --undo <receipt_id>')


def apply_item(facade, item, before_write=None, *, expected_sha256=None):
    """Check the approved file and precedence under the same lease as the write."""
    if getattr(facade, '_is_foreign_runtime', lambda: False)():
        return {'ok': False}
    target, model = item.get('target'), item.get('model')
    if target != RECOMMENDED_WINDOW or not isinstance(model, str) or not model:
        return {'ok': False}
    with facade._settings_lock(user_initiated=True) as acquired:
        if not acquired:
            return {'ok': False}
        identity = getattr(facade, '_settings_file_identity', lambda: None)()
        scope = item.get('target_scope')
        if scope:
            path = facade.SETTINGS_PATH.resolve(strict=True)
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            if str(path) != scope['settings'] or digest != (expected_sha256 or scope['settings_sha256']):
                return {'ok': False}
        settings, ok = facade._read_settings_for_write()
        if not ok or not isinstance(settings, dict):
            return {'ok': False}
        in_env, theirs = _env_window(settings)
        if theirs or in_env is not bool(item.get('in_env')):
            return {'ok': False}
        models = settings.get('modelSettings')
        model_settings = models.get(model) if isinstance(models, dict) and not in_env else None
        per_model = isinstance(model_settings, dict) and 'autoCompactWindow' in model_settings
        if 'per_model' in item and item['per_model'] is not per_model:
            return {'ok': False}
        container = settings['env'] if in_env else model_settings if per_model else settings
        key = earlier_compaction.ENV_NAME if in_env else 'autoCompactWindow'
        previous = container.get(key)
        existed = key in container
        receipt = {'ok': True, 'before': previous, 'before_exists': existed, 'after': target,
                   'model': model if per_model else None, **({'place': 'env'} if in_env else {})}
        if before_write is not None:
            before_write(receipt)
        container[key] = str(target) if in_env else target
        if not facade._write_settings_atomic_locked(settings, expect_identity=identity):
            return {'ok': False}
        return receipt


def undo_item(facade, receipt):
    """Restore only this setting, refusing to overwrite a later edit."""
    if getattr(facade, '_is_foreign_runtime', lambda: False)():
        return False
    with facade._settings_lock(user_initiated=True) as acquired:
        if not acquired:
            return False
        identity = getattr(facade, '_settings_file_identity', lambda: None)()
        settings, ok = facade._read_settings_for_write()
        if not ok or not isinstance(settings, dict):
            return False
        model = receipt.get('model')
        if receipt.get('place') == 'env':
            env = settings.get('env')
            if not isinstance(env, dict) or str(env.get(earlier_compaction.ENV_NAME)) != str(receipt.get('after')) or not receipt.get('before_exists'):
                return False
            env[earlier_compaction.ENV_NAME] = receipt['before']
            return bool(facade._write_settings_atomic_locked(settings, expect_identity=identity))
        if model is not None:
            models = settings.get('modelSettings')
            container = models.get(model) if isinstance(models, dict) else None
        else:
            container = settings
        if not isinstance(container, dict) or container.get('autoCompactWindow') != receipt.get('after'):
            return False
        if receipt.get('before_exists'):
            container['autoCompactWindow'] = receipt['before']
        else:
            container.pop('autoCompactWindow', None)
        allow = {'autoCompactWindow'} if model is None and not receipt.get('before_exists') else None
        return bool(facade._write_settings_atomic_locked(settings, allow_removing_keys=allow, expect_identity=identity))


def _load_shadow_evaluator():
    """Load the offline shadow evaluator (kept outside _measure/ mandatory hook sources)."""
    scripts_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import milestone_compact_shadow  # noqa: PLC0415
    return milestone_compact_shadow


def shadow_milestone_report(facade, *, sessions=None, days=30, thresholds=None,
                            survival=None, budget=None, indispensable_floor_tokens=None,
                            aggregates_only=True):
    """Evaluate 150K/200K/250K/300K milestone policies in pure shadow mode.

    Runs off hook paths only; never modifies settings or model-visible output.
    Preserves observed compactions, cache reads, write TTLs, and timestamps;
    never manufactures settled/safe_pause evidence or emits raw filenames.
    """
    milestone_compact_shadow = _load_shadow_evaluator()
    if sessions is None:
        raw_sessions = _recent_sessions(facade, include_paths=True, days=days)
        sessions = []
        for idx, item in enumerate(raw_sessions):
            turns = item[0]
            boundaries = sorted(item[1]) if len(item) > 1 and item[1] else []
            model = next((t.get('model') for t in turns if t.get('model')), None)
            has_1h = any(int(t.get('cache_creation_1h') or 0) > 0 for t in turns)
            has_5m = any(
                int(t.get('cache_creation_5m') or 0) > 0
                or (int(t.get('cache_creation') or 0) > 0 and int(t.get('cache_creation_1h') or 0) == 0)
                for t in turns
            )
            ttl = '1h' if has_1h else ('5m' if has_5m else '1h')
            b_idx = 0
            epoch = 0
            adapted_turns = []
            for t_idx, t in enumerate(turns):
                stamp = t.get('stamp')
                crossed_boundary = False
                while b_idx < len(boundaries) and stamp is not None and boundaries[b_idx] <= stamp:
                    epoch += 1
                    crossed_boundary = True
                    b_idx += 1
                cw1 = int(t.get('cache_creation_1h') or 0)
                cw_tot = int(t.get('cache_creation') or 0)
                cw5 = int(t.get('cache_creation_5m') or max(0, cw_tot - cw1))
                adapted = {
                    'turn_id': f"turn-{t_idx + 1}",
                    'model': t.get('model') or model,
                    'timestamp': stamp.isoformat() if hasattr(stamp, 'isoformat') else t.get('timestamp'),
                    'epoch': epoch,
                    'compaction_boundary': crossed_boundary,
                    'context_tokens': int(t.get('context') or 0),
                    'cache_read_tokens': int(t.get('cache_read') or 0),
                    'cache_write_1h_tokens': cw1,
                    'cache_write_5m_tokens': cw5,
                    'work_state_observed': bool(t.get('work_state_observed', False)),
                }
                for key in (
                    'settled', 'safe_pause', 'completion_cue', 'unsettled_edit',
                    'interrupted_edit', 'failing_test_mid_fix', 'pending_question',
                    'unanswered_question', 'pending_work', 'unfinished_work',
                    'incomplete_batch', 'open_tool_calls', 'checks', 'failures',
                ):
                    if key in t:
                        adapted[key] = t[key]
                adapted_turns.append(adapted)
            sessions.append({
                'session_id': f"session-{idx + 1}",
                'model': model,
                'cache_write_ttl': ttl,
                'turns': adapted_turns,
            })
    kwargs = {'facade': facade, 'survival': survival, 'budget': budget,
              'indispensable_floor_tokens': indispensable_floor_tokens,
              'aggregates_only': aggregates_only}
    if thresholds is not None:
        kwargs['thresholds'] = thresholds
    return milestone_compact_shadow.evaluate_shadow_corpus(sessions, **kwargs)


def main(facade, args):
    """Show advice without changing settings."""
    if '--record-earlier' in args:
        return earlier_compaction.record_command(facade, args)
    allowed = {'--json', '--shadow-milestones'}
    if any(arg not in allowed for arg in args):
        print('Usage: measure.py autocompact-advice [--json] [--shadow-milestones]')
        return 2
    if '--shadow-milestones' in args:
        milestone_compact_shadow = _load_shadow_evaluator()
        report = shadow_milestone_report(facade, aggregates_only=True)
        if '--json' in args:
            print(json.dumps(milestone_compact_shadow.strip_private_details(report)))
        else:
            print(milestone_compact_shadow.format_shadow_report_markdown(report))
        return 0
    advice = recommend(facade)
    if '--json' in args:
        print(json.dumps(advice))
    elif advice is None:
        print('No compact-window recommendation is available.')
    elif advice.get('blocked'):
        print(advice['text'])
    else:
        location = 'model-specific setting' if advice['per_model'] else 'top-level setting'
        print('Recommended window: {:,} ({}, estimated net ${:.2f}/month).'.format(advice['target'], location, advice['net_usd_month']))
        print(advice['text'])
    return 0
