"""What compacting earlier saved, against the window that was set before.

The session is walked once with a second, imagined context: what it would have held
with the old window. Each later request is worth the difference at its own rate, until
the old window would have compacted too. From there the other session can be the smaller
one, so the difference may go below zero, and those requests count with their minus.
"""
from datetime import datetime, timedelta, timezone
import json
import os
import statistics

from . import limit_units

# Claude Code compacts this far below a window somebody set: 500K fired at 467K
# and 300K at 268K (medians of 164 and 1,675 compactions). Its own defaults are
# already the size at which it fires.
RESERVE = 33000
DEFAULT_FIRING_SIZES = (367000, 967000)
# A compaction this far below the window is still the window's own.
BAND = 60000
# The careful end, on purpose: a compaction is charged for reading this much back in,
# with extra requests, and for a summary twice as long as the text it left behind.
READ_BACK = 60000
EXTRA_REQUESTS = 4
SUMMARY_FACTOR = 2
CHARS_PER_TOKEN = 3
UNKNOWN_SUMMARY = 20000
# Windows Token Optimizer has recommended. Any other value was not our advice.
ADVISED_WINDOWS = (300000, 400000)
ENV_NAME = 'CLAUDE_CODE_AUTO_COMPACT_WINDOW'


def fires_at(window):
    return window if window in DEFAULT_FIRING_SIZES else window - RESERVE


def by_window(before, window):
    """Whether a compaction at this size was started by this window."""
    return window - BAND <= before <= window


def _write_rate(card, turn):
    if int(turn.get('cache_creation_1h') or 0):
        return card.get('cache_write_1h', card['input'] * 2)
    return card.get('cache_write', card['input'] * 1.25)


def replay(facade, turns, events, stops=()):
    """{boundary id: signed estimate} for the compactions the new window started.

    Any other compaction (`stops`) puts both sessions at the same size again."""
    marks = sorted([(event['stamp'], 1, event) for event in events] + [(stop, 0, None) for stop in stops],
                   key=lambda mark: mark[:2])
    cards, found = {}, {}

    def card_for(turn):
        key = (turn.get('model'), turn['stamp'].date(), turn['context'] > 200000)
        if key not in cards:
            card = limit_units._resolve_card(facade, key[0], per_request=True, full_input=turn['context'], as_of=turn['stamp'])
            cards[key] = card if card and card.get('input') and card.get('cache_read') is not None and card.get('output') is not None else None
        return cards[key]

    def add(row, usd, card, tokens=0, own=0.0):
        row['cost_saved_usd'] += usd
        row['net_limit_units'] += usd * 1000000 / card['input']
        row['tokens_saved'] += tokens
        row['own_cost_usd'] += own

    gap, row, pending, last, position = 0, None, None, None, 0
    left = wrote = summary = 0
    for turn in sorted(turns, key=lambda t: t['stamp']):
        while position < len(marks) and marks[position][0] < turn['stamp']:
            pending = marks[position][2]
            if pending is None or last is None:
                gap, row, pending = 0, None, None
            position += 1
        card, context = card_for(turn), turn['context']
        if card is None or not context:
            if card is None:
                gap, row, pending = 0, None, None
            last = turn
            continue
        read, write = card['cache_read'], _write_rate(card, turn)
        idle = (turn['stamp'] - last['stamp']).total_seconds() if last else 0
        lifetime = 3600 if last and int(last.get('cache_creation_1h') or 0) else 300
        if pending:
            event, pending = pending, None
            row = found[event['boundary_id']] = {'tokens_saved': 0, 'cost_saved_usd': 0.0, 'net_limit_units': 0.0,
                                                 'own_cost_usd': 0.0, 'turns': 0}
            dropped = event['before'] - context - READ_BACK
            if dropped <= 0:
                gap, row, last = 0, None, turn
                continue
            chars = int(event.get('summary_chars') or 0)
            summary = chars / CHARS_PER_TOKEN * SUMMARY_FACTOR if chars else max(UNKNOWN_SUMMARY, int(event.get('after') or 0))
            left, wrote = context, int(turn.get('cache_creation') or 0)
            cold = (event['stamp'] - last['stamp']).total_seconds() > lifetime
            cost = (event['before'] * (write if cold else read) + summary * card['output'] + (wrote + READ_BACK) * write
                    + EXTRA_REQUESTS * (left + READ_BACK) * read) / 1000000
            add(row, -cost, card, own=cost)
            row['turns'] = 1
            gap += dropped
            old = event['old_fires_at']
        elif row is not None:
            row['turns'] += 1
            if context + gap >= old:
                add(row, (old * read + summary * card['output'] + (wrote + READ_BACK) * write
                          + EXTRA_REQUESTS * (left + READ_BACK) * read) / 1000000, card)
                gap = min(0, left + READ_BACK - context)
            else:
                cold = int(turn.get('cache_read') or 0) < context * .5 and idle > lifetime
                add(row, gap * (write if cold else read) / 1000000, card, tokens=gap)
        last = turn
    return found


def env_value(facade, settings, use_process=True):
    """The window the environment sets for Claude Code, or None."""
    from . import lean_resume_threshold
    raw = (settings.get('env') or {}).get(ENV_NAME, os.environ.get(ENV_NAME) if use_process else None)
    return None if raw is None else lean_resume_threshold.env_window(facade, raw, os.environ) or 0


def _window_in(facade, settings):
    """(place, window) a settings file asks for, its environment block first."""
    window = env_value(facade, settings, use_process=False)
    return ('env', window) if window is not None else ('settings', settings.get('autoCompactWindow'))


def _sizes(facade, since):
    """(time, size) of each automatic compaction still on disk."""
    from . import autocompact_advice, report_work
    conn = facade._open_trends_db_readonly(timeout=1.0)
    try:
        paths = [row[0] for row in conn.execute('SELECT DISTINCT jsonl_path FROM session_log WHERE COALESCE(last_activity_day,date) >= ? '
                                                'AND COALESCE(is_sidechain,0)=0', (since.date().isoformat(),)) if row[0]]
    finally:
        conn.close()
    found = {}
    for path in paths:
        try:
            for event in report_work.cached('auto-compact-sizes', path, lambda: autocompact_advice._automatic_boundaries(path)):
                if event['stamp'] >= since:
                    found[event['boundary_id'] or (path, event['stamp'])] = (event['stamp'], event['before'])
        except OSError:
            continue
    return list(found.values())


def plan_record(facade, backup_path):
    """The receipt for a change made on our advice but without our button, or why not.

    Nothing is taken on trust: the old window must be in the backup, the new one in
    force now, and the sizes at which Claude Code compacted must show both."""
    from . import apply_safe
    path = facade.Path(backup_path).expanduser()
    try:
        raw = path.read_bytes()
        backup = json.loads(raw.decode('utf-8'))
        changed = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)
    except (OSError, ValueError):
        return None, 'That settings backup cannot be read.'
    settings, _ = facade._read_settings_json()
    if not isinstance(backup, dict) or not isinstance(settings, dict):
        return None, 'That file is not a settings backup.'
    place, before = _window_in(facade, backup)
    now_place, after = _window_in(facade, settings)
    if type(before) is not int or before <= 0:
        return None, 'That backup holds no compact window, so the old value is not proven.'
    if place != now_place or after not in ADVISED_WINDOWS:
        return None, 'The window in force now is not one Token Optimizer recommended.'
    if after >= before:
        return None, 'The window did not get smaller.'
    rows = apply_safe._receipts(facade)
    undone = {row.get('undo_of') for row in rows if row.get('ok')}
    if any(item.get('kind') == 'autocompact_window' and item.get('ok') and row.get('status') == 'complete' and row.get('receipt_id') not in undone
           for row in rows for item in row.get('items', [])):
        return None, 'A compact window change is already recorded.'
    moment = changed.replace(tzinfo=None)
    sizes = _sizes(facade, moment - timedelta(days=30))
    earlier = [size for stamp, size in sizes if stamp < moment]
    later = [size for stamp, size in sizes if stamp >= moment]
    near = lambda sizes, window: sum(by_window(size, window) for size in sizes)  # noqa: E731
    if near(earlier, before) < 3 or near(earlier, after) >= near(earlier, before):
        return None, 'Your sessions do not show compactions at the old window before the change.'
    if near(later, before) >= max(1, near(later, after)):
        return None, 'Your sessions do not show that the new window took over after the change.'
    receipt_id = 'afterwards-' + apply_safe.targets.digest(raw)[:20]
    item = {'id': 'autocompact_window', 'kind': 'autocompact_window', 'ok': True, 'before': before, 'after': after,
            'previous_window': before, 'main_model': None, 'applied_at': changed.isoformat(),
            'setting': {'place': place, 'model': None, 'before': before, 'before_exists': True, 'after': after}}
    return {'receipt_id': receipt_id, 'status': 'complete', 'ts': datetime.now().isoformat(), 'items': [item],
            'selected_ids': ['autocompact_window'], 'recorded_afterwards': True,
            'note': "Recorded afterwards. Changed on Token Optimizer's advice, not with its button.",
            'proof': {'backup': str(path), 'backup_sha256': apply_safe.targets.digest(raw),
                      'compactions_at_old_window': near(earlier, before), 'median_before': int(statistics.median(earlier)),
                      'compactions_at_new_window': near(later, after), 'median_after': int(statistics.median(later))}}, None


def record(facade, backup_path, *, confirmed=False):
    """Preview the receipt, or write it once after a yes. Settings are never touched."""
    from . import apply_safe
    if facade._is_foreign_runtime():
        return {'ok': False, 'error': 'This works in Claude Code only.'}
    with apply_safe.targets.receipt_lock(facade) as held:
        if not held:
            return {'ok': False, 'error': 'Another cleanup or undo is active.'}
        receipt, why = plan_record(facade, backup_path)
        if receipt is None:
            return {'ok': False, 'error': why}
        if not confirmed:
            return {'ok': True, 'written': False, 'receipt': receipt}
        apply_safe._append_receipt(facade, receipt)
        written = any(row.get('receipt_id') == receipt['receipt_id'] for row in apply_safe._receipts(facade))
        return {'ok': written, 'written': written, 'receipt': receipt}


def record_command(facade, args):
    """measure.py autocompact-advice --record-earlier <settings backup> [--yes] [--json]"""
    rest = [arg for arg in args if arg not in ('--record-earlier', '--yes', '--json')]
    if len(rest) != 1:
        print('Usage: measure.py autocompact-advice --record-earlier <settings backup> [--yes] [--json]')
        return 2
    result = record(facade, rest[0], confirmed='--yes' in args)
    if '--json' in args:
        print(json.dumps(result, sort_keys=True))
    elif not result['ok']:
        print('Not recorded. ' + (result.get('error') or 'The receipt could not be read back.'))
    else:
        item, proof = result['receipt']['items'][0], result['receipt']['proof']
        print('Compact window {:,} -> {:,}, changed {}.'.format(item['before'], item['after'], item['applied_at'][:16].replace('T', ' ') + ' UTC'))
        print('Proof: {:,} compactions at the old window before (median {:,} tokens), {:,} at the new one after (median {:,}).'.format(
            proof['compactions_at_old_window'], proof['median_before'], proof['compactions_at_new_window'], proof['median_after']))
        print(result['receipt']['note'])
        print('Recorded.' if result['written'] else 'Nothing written yet. Add --yes to record it.')
    return 0 if result['ok'] else 1
