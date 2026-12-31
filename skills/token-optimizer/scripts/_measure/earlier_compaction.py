"""What compacting earlier saved, against the window that was set before.

The session is walked once with a second, imagined context: what it would have held
with the old window. Each later request is worth the difference at its own rate, until
the old window would have compacted too. From there the other session can be the smaller
one, so the difference may go below zero, and those requests count with their minus.
"""
from datetime import datetime, timezone
import json
import os
import statistics
import uuid

from . import limit_units

# Claude Code compacts this far below a window somebody set: 500K fired at 467K
# and 300K at 268K (medians of 164 and 1,675 compactions). Its own defaults are
# already the size at which it fires.
RESERVE = 33000
DEFAULT_FIRING_SIZES = (367000, 967000)
# A compaction this far below the window is still the window's own.
BAND = 60000
# What a compaction costs beside its rebuild: measured values, never a worst case, because
# a worst case per compaction grows with every compaction until it hides the whole saving.
# docs/METHODOLOGY.md ("Measured charges") holds the evidence for each, and
# tests/test_savings_both_ways.py fails when code and evidence differ.
# Model: (tokens read back in, extra requests). Unlisted models take the largest measured.
READ_BACK = {'claude-opus-5-5': (5000, .6), 'claude-opus-5-6': (17000, .6)}
SUMMARY_FACTOR = 1.25
# The summary call reads the conversation once, and sends (uncached, cache write) this much besides.
SUMMARY_CALL = (8100, 3200)
CHARS_PER_TOKEN = 3
UNKNOWN_SUMMARY = 20000
# Windows Token Optimizer has recommended. Any other value was not our advice.
ADVISED_WINDOWS = (300000, 400000)
# Compactions needed on each side before a change counts as seen.
AT_LEAST = 10
ENV_NAME = 'CLAUDE_CODE_AUTO_COMPACT_WINDOW'


def fires_at(window, by_hand=False):
    return window if window in DEFAULT_FIRING_SIZES and not by_hand else window - RESERVE


def by_window(before, window):
    """Whether a compaction at this size was started by this window."""
    return window - BAND <= before <= window


def _write_rate(card, turn):
    if int(turn.get('cache_creation_1h') or 0):
        return card.get('cache_write_1h', card['input'] * 2)
    return card.get('cache_write', card['input'] * 1.25)


def _read_back(model):
    return READ_BACK.get(model) or max(READ_BACK.values())


def _compaction(size, rate, card, write, summary, left, wrote, back, extra):
    """Bill of one compaction at this size, up to and with the first request after it."""
    read, (fresh, stored) = card['cache_read'], SUMMARY_CALL
    return (size * rate + fresh * card['input'] + stored * write + summary * card['output'] + (wrote + back) * write
            + max(0, left - wrote) * read + extra * (left + back) * read) / 1000000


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
    left = wrote = summary = back = extra = owed = 0
    # Claude Code writes its own error lines as turns too. They are no requests and end nothing.
    for turn in sorted((t for t in turns if t['context']), key=lambda t: t['stamp']):
        ended = None
        while position < len(marks) and marks[position][0] < turn['stamp']:
            pending = marks[position][2]
            if pending is None or last is None:
                ended = ended or (row, gap, marks[position][0])
                gap, row, pending = 0, None, None
            position += 1
        card, context = card_for(turn), turn['context']
        if card is None:
            gap, row, pending, last = 0, None, None, turn
            continue
        read, write = card['cache_read'], _write_rate(card, turn)
        idle = (turn['stamp'] - last['stamp']).total_seconds() if last else 0
        lifetime = 3600 if last and int(last.get('cache_creation_1h') or 0) else 300
        if ended and ended[0] is not None:
            # The other compaction reads the larger session too, so the difference counts once more.
            late = (ended[2] - last['stamp']).total_seconds() > lifetime
            add(ended[0], ended[1] * (write if late else read) / 1000000, card, tokens=ended[1])
        if pending:
            event, pending = pending, None
            row = found[event['boundary_id']] = {'tokens_saved': 0, 'cost_saved_usd': 0.0, 'net_limit_units': 0.0,
                                                 'own_cost_usd': 0.0, 'turns': 0}
            back, extra = _read_back(turn.get('model'))
            dropped = event['before'] - context - back
            if dropped <= 0:
                gap, row, last = 0, None, turn
                continue
            chars = int(event.get('summary_chars') or 0)
            summary = chars / CHARS_PER_TOKEN * SUMMARY_FACTOR if chars else max(UNKNOWN_SUMMARY, int(event.get('after') or 0))
            left, wrote = context, int(turn.get('cache_creation') or 0)
            cold = (event['stamp'] - last['stamp']).total_seconds() > lifetime
            old, rate = event['old_fires_at'], write if cold else read
            cost = _compaction(event['before'], rate, card, write, summary, left, wrote, back, extra)
            if event['before'] + gap >= old:
                # Both sessions compact here, and both start again from the same size.
                add(row, _compaction(old, rate, card, write, summary, left, wrote, back, extra) - cost, card, own=cost)
                row['turns'], gap, owed, last = 1, 0, back, turn
                continue
            # The other session pays for this request too: at the size it has grown to by now, with the newest text written.
            newest = max(0, event['before'] - last['context'])
            add(row, ((event['before'] + gap) * rate + newest * (write - rate)) / 1000000 - cost, card, own=cost)
            row['turns'] = 1
            gap, owed = gap + dropped, back
        elif row is not None:
            row['turns'] += 1
            # A model has no cache of its own yet at its first request, so both sessions write everything again.
            cold = int(turn.get('cache_read') or 0) < context * .5 and (idle > lifetime or turn.get('model') != last.get('model'))
            # The extra requests exist only because we compacted. The larger session never makes them.
            shared = 1 - min(1, max(0, extra - (row['turns'] - 2)))
            rate = write if cold else read
            # What is read back in after our compaction is already in its bill, so it is not new text again.
            newest = max(0, context - last['context'])
            owed, newest = max(0, owed - newest), max(0, newest - owed)
            if shared and context + gap >= old:
                add(row, _compaction(old, rate, card, write, summary, left, wrote, back, extra)
                    - (context * rate + newest * (write - rate)) / 1000000, card)
                # Never above zero: right after our own compaction, our reading back is still to come.
                gap = min(0, left + back - context)
            else:
                add(row, shared * gap * rate / 1000000, card, tokens=int(shared * gap))
        last = turn
    return found


def env_value(facade, settings, use_process=True):
    """The window the environment sets for Claude Code, or None. Claude Code ignores a value it cannot read."""
    from . import lean_resume_threshold
    raw = (settings.get('env') or {}).get(ENV_NAME, os.environ.get(ENV_NAME) if use_process else None)
    return None if raw is None else lean_resume_threshold.env_window(facade, raw, os.environ)


def _in_force(facade, settings, use_process=True):
    """[(place, model, window)] of the windows set: the environment beats every model, a model beats the rest."""
    window = env_value(facade, settings, use_process)
    if window is not None:
        return [('env', None, window)]
    models = settings.get('modelSettings')
    found = [('settings', name, entry.get('autoCompactWindow')) for name, entry in (models.items() if isinstance(models, dict) else ())
             if isinstance(entry, dict) and entry.get('autoCompactWindow') is not None]
    if settings.get('autoCompactWindow') is not None:
        found.append(('settings', None, settings['autoCompactWindow']))
    return found


def _sizes(facade):
    """(time, size) of each automatic compaction still on disk, oldest first."""
    from . import autocompact_advice, report_work
    conn = facade._open_trends_db_readonly(timeout=1.0)
    try:
        paths = [row[0] for row in conn.execute('SELECT DISTINCT jsonl_path FROM session_log WHERE COALESCE(is_sidechain,0)=0') if row[0]]
    finally:
        conn.close()
    found = {}
    for path in paths:
        try:
            for event in report_work.cached('auto-compact-sizes', path, lambda: autocompact_advice._automatic_boundaries(path)):
                found[event['boundary_id'] or (path, event['stamp'])] = (event['stamp'], event['before'])
        except OSError:
            continue
    return sorted(found.values())


def find_change(sizes, window):
    """When compactions moved from one larger size to this window's own, or None.

    Needs AT_LEAST on each side, one clear old size, and hardly any large ones after."""
    larger = [size > window for _, size in sizes]
    ours = [by_window(size, window) for _, size in sizes]
    best = score = None
    before = after = 0
    total_ours = sum(ours)
    seen_larger = seen_ours = 0
    for n in range(len(sizes)):
        if ours[n]:
            now = seen_larger + (total_ours - seen_ours)
            if score is None or now > score:
                best, score, before, after = n, now, seen_larger, total_ours - seen_ours
        seen_larger += larger[n]
        seen_ours += ours[n]
    if best is None or before < AT_LEAST or after < AT_LEAST:
        return None
    large_after = sum(larger[best:])
    small_before = sum(ours[:best])
    if large_after * 10 > after or small_before * 2 > before:
        return None
    old = sorted(size for (_, size), big in zip(sizes[:best], larger[:best]) if big)
    group = max(([size for size in old if abs(size - middle) <= middle * .03] for middle in old), key=len)
    if len(group) < AT_LEAST or len(group) * 2 < len(old):
        return None
    return {'at': sizes[best][0], 'old_size': int(statistics.median(group)), 'before': len(group), 'after': after,
            'new_size': int(statistics.median(size for (_, size), own in zip(sizes[best:], ours[best:]) if own))}


def old_window(size):
    """The window that fires at this size. Claude Code's own defaults count as today's default."""
    if any(abs(size - default) <= default * .03 for default in DEFAULT_FIRING_SIZES):
        return DEFAULT_FIRING_SIZES[0]
    return int(round((size + RESERVE) / 10000.0)) * 10000


def plan_record(facade, backup_path=None):
    """The receipt for a change made on our advice but without our button, or why there is none.

    The change is read from the person's own sessions, never typed in. A settings backup
    is extra proof: it names the exact old window and has to agree with the sessions."""
    from . import apply_safe
    settings, _ = facade._read_settings_json()
    now = [entry for entry in _in_force(facade, settings if isinstance(settings, dict) else {}) if entry[2] in ADVISED_WINDOWS]
    if not now:
        return None, 'The compact window set now is not one Token Optimizer recommended.'
    window = now[0][2]
    rows = apply_safe._receipts(facade)
    undone = {row.get('undo_of') for row in rows if row.get('ok')}
    if any(item.get('kind') == 'autocompact_window' and item.get('ok') and row.get('status') == 'complete' and row.get('receipt_id') not in undone
           for row in rows for item in row.get('items', [])):
        return None, 'A compact window change is already recorded.'
    change = find_change(_sizes(facade), window)
    if change is None:
        return None, 'Your sessions do not show a clear change from a larger window to this one.'
    before = old_window(change['old_size'])
    proof = {'compactions_at_old_size': change['before'], 'median_before': change['old_size'],
             'compactions_at_new_size': change['after'], 'median_after': change['new_size']}
    if backup_path is not None:
        try:
            raw = facade.Path(backup_path).expanduser().read_bytes()
            saved = json.loads(raw.decode('utf-8'))
            entries = dict((entry[:2], entry[2]) for entry in _in_force(facade, saved, use_process=False))
        except (OSError, ValueError, AttributeError):
            return None, 'That settings backup cannot be read.'
        exact = entries.get(now[0][:2])
        if type(exact) is not int or abs(fires_at(exact) - change['old_size']) > change['old_size'] * .03:
            return None, 'That settings backup does not show the window your sessions had before.'
        before = exact
        proof.update(backup=str(backup_path), backup_sha256=apply_safe.targets.digest(raw))
    if fires_at(window) >= fires_at(before):
        return None, 'Claude Code compacts at that size by itself today, so there is nothing to count.'
    at = change['at'].replace(tzinfo=timezone.utc).isoformat()
    items = [{'id': 'autocompact_window', 'kind': 'autocompact_window', 'ok': True, 'before': before, 'after': value,
              'previous_window': before, 'main_model': model, 'applied_at': at,
              'setting': {'place': place, 'model': model, 'after': value}} for place, model, value in now if value == window]
    return {'receipt_id': 'afterwards-' + uuid.uuid4().hex, 'status': 'complete', 'ts': datetime.now().isoformat(), 'items': items,
            'selected_ids': ['autocompact_window'], 'recorded_afterwards': True, 'proof': proof,
            'note': "Recorded afterwards. Changed on Token Optimizer's advice, not with its button."}, None


def record(facade, backup_path=None, *, confirmed=False):
    """Preview the receipt, or write it once after a yes. Settings are never touched."""
    from . import apply_safe, autocompact_advice
    if facade._is_foreign_runtime():
        return {'ok': False, 'error': 'This works in Claude Code only.'}
    with apply_safe.targets.receipt_lock(facade) as held:
        if not held:
            return {'ok': False, 'error': 'Another cleanup or undo is active.'}
        receipt, why = plan_record(facade, backup_path)
        if receipt is None:
            return {'ok': False, 'error': why}
        if not confirmed:
            return {'ok': True, 'written': False, 'receipt': receipt, 'estimate_usd': autocompact_advice.preview_usd(facade, receipt)}
        apply_safe._append_receipt(facade, dict(receipt, confirmed_by_user=True))
        written = any(row.get('receipt_id') == receipt['receipt_id'] for row in apply_safe._receipts(facade))
        return {'ok': written, 'written': written, 'receipt': receipt}


def record_command(facade, args):
    """measure.py autocompact-advice --record-earlier [settings backup] [--yes] [--json]"""
    rest = [arg for arg in args if arg not in ('--record-earlier', '--yes', '--json')]
    if len(rest) > 1 or any(arg.startswith('-') for arg in rest):
        print('Usage: measure.py autocompact-advice --record-earlier [settings backup] [--yes] [--json]')
        return 2
    if '--json' not in args:
        print('Reading your sessions. With a long history this takes a few minutes.', flush=True)
    result = record(facade, rest[0] if rest else None, confirmed='--yes' in args)
    if '--json' in args:
        print(json.dumps(result, sort_keys=True))
    elif not result['ok']:
        print('Not recorded. ' + (result.get('error') or 'The receipt could not be read back.'))
    else:
        item, proof = result['receipt']['items'][0], result['receipt']['proof']
        print('Your compact window went from {:,} to {:,} around {} UTC.'.format(item['before'], item['after'], item['applied_at'][:16].replace('T', ' ')))
        print('{:,} compactions at about {:,} tokens before, {:,} at about {:,} after.'.format(
            proof['compactions_at_old_size'], proof['median_before'], proof['compactions_at_new_size'], proof['median_after']))
        if result['written']:
            print('Recorded. Your next report counts it.')
        else:
            usd = result['estimate_usd']
            print('Estimate since then: ' + ('${:,.2f} saved.'.format(usd) if usd > 0 else 'no saving.'))
            print("Nothing is recorded yet. Add --yes only if you made this change on Token Optimizer's advice.")
    return 0 if result['ok'] else 1
