"""What to change and what each change is worth: the list `measure.py next` prints.

Prints the values other commands already computed (`next`, `apply-safe` and the
usage recommendations record). It prices nothing itself, and its total never
adds two lines that can claim the same dollars.
"""
import time

from . import next_actions

# Largest record age, in days, worth quoting: it refreshes daily when in use.
RECORD_MAX_DAYS = 7

# Plan item kinds -> the pool their dollars come from. Items of one pool are
# separate components, so they add up; pools named together in OVERLAPS do not.
KIND_POOL = {'unused_skill': 'skills', 'duplicate_skill': 'skills', 'trim_skill_listing': 'skills',
             'dedupe_instructions': 'instructions',
             'unused_mcp': 'mcp', 'stabilize_mcp': 'mcp', 'defer_mcp': 'mcp', 'enable_tool_search': 'mcp',
             'autocompact_window': 'window', 'cold_guard': 'cold_fresh', 'keepwarm_auto': 'keepwarm'}

# Pools that price the same tokens:
# - archiving skills is part of trimming the skill list
# - a smaller context (setup trims, earlier compaction) re-reads less and
#   rebuilds less after a pause; warm-ups avoid those same rebuilds
# - routing reprices the fresh input and output that the other two avoid
OVERLAPS = {frozenset(pair) for pair in (
    ('skills', 'skill_list'),
    ('skills', 'window'), ('mcp', 'window'), ('skill_list', 'window'), ('instructions', 'window'),
    ('skills', 'cold_fresh'), ('mcp', 'cold_fresh'), ('skill_list', 'cold_fresh'), ('instructions', 'cold_fresh'),
    ('skills', 'keepwarm'), ('mcp', 'keepwarm'), ('skill_list', 'keepwarm'), ('instructions', 'keepwarm'),
    ('window', 'cold_fresh'), ('window', 'keepwarm'), ('cold_fresh', 'keepwarm'),
    ('routing', 'writes'), ('routing', 'stale_reads'),
)}
# The plan total, used when its items are unknown, can hold any plan pool.
OVERLAPS |= {frozenset(('apply_safe', pool)) for pool in
             ('skills', 'mcp', 'skill_list', 'instructions', 'window', 'cold_fresh', 'keepwarm')}
# That total may already add overlapping items, so it is shown but never counted.
UNCOUNTED_POOLS = {'apply_safe'}


def _line(ident, pool, label, usd, bound, how):
    return {'id': ident, 'pool': pool, 'label': label, 'usd_month': usd, 'bound': bound, 'how': how}


def _plan_lines(report):
    """One line per safe change, or None when the items do not match the plan total."""
    if report.get('evidence_stale'):
        return None
    items = report.get('items')
    items = [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []
    # An unlisted kind has no known pool: show the plan as one line, not part of it.
    if any(not item.get('label') or not isinstance(item['label'], str)
           or not isinstance(item.get('kind'), str) or item['kind'] not in KIND_POOL for item in items):
        return None
    # A preview without an approval target stays one uncounted forecast.
    total = next((next_actions._number(row[2]) for row in report['candidates']
                  if row[0] == 'apply_safe' and row[3] == 'firm'), None)
    priced = [next_actions._number(item.get('net_usd_month')) for item in items]
    if not items or total is None or abs(sum(v for v in priced if v) - total) > 0.01:
        return None
    lines = [_line(str(item.get('id')), KIND_POOL[item['kind']], item.get('label'), value, 'firm',
                   'Run /token-optimizer:apply-safe.')
             for item, value in zip(items, priced) if value is None or value > 0]
    return lines or None


def _record_lines(facade, now, taken):
    """Priced settings advice from the daily usage record, when it is complete and recent."""
    record = facade._recs_read_record()
    if (not record or not record.get('complete') or record.get('window_days') != 30
            or not 0 <= now - (next_actions._number(record.get('measured_ts')) or 0) < RECORD_MAX_DAYS * 86400):
        return []
    lines = []
    items = record.get('items')
    for item in items if isinstance(items, list) else ():
        if not isinstance(item, dict) or item.get('state') != 'recommend':
            continue
        numbers = item.get('numbers')
        numbers = numbers if isinstance(numbers, dict) else {}
        if item.get('id') == 'compact_window' and 'window' not in taken:
            value = next_actions._number(numbers.get('net_usd'))
            label, pool = 'Compact earlier', 'window'
        elif item.get('id') == 'subagent_cache':
            value = next_actions._number(numbers.get('measure'))
            # Turning it off is worth what it currently costs.
            if value is not None and item.get('direction') == 'off':
                value = -value
            label = 'Turn {} the 1-hour subagent cache'.format('off' if item.get('direction') == 'off' else 'on')
            pool = 'subagent_cache'
        else:
            continue
        if value is not None and value > 0:
            how = ('Run {}'.format(item['command']) if item.get('command')
                   else item.get('tradeoff') or 'See /token-optimizer:quick.')
            lines.append(_line(item['id'], pool, label, value, 'firm', how))
    return lines


def _pick(pools):
    """The highest-value set of pools in which no two overlap (exact; there are few pools)."""
    names = sorted(pools)
    best, best_value = (), 0.0
    for mask in range(1 << len(names)):
        chosen = [name for bit, name in enumerate(names) if mask >> bit & 1]
        if any(frozenset((a, b)) in OVERLAPS for i, a in enumerate(chosen) for b in chosen[i + 1:]):
            continue
        value = sum(pools[name] for name in chosen)
        if value > best_value:
            best, best_value = chosen, value
    return set(best), best_value


def build(facade, report, now=None):
    """Lines sorted by value, with the overlap-free total."""
    now = time.time() if now is None else now
    hidden = {row['id']: row['why'] for row in next_actions._result(facade, report, True)['hidden']}
    lines = []
    plan = _plan_lines(report)
    if hidden.get('apply_safe') != 'declined':
        lines += plan or ()
    for ident, label, value, bound, _basis, how in report['candidates']:
        if hidden.get(ident) in ('declined', 'routing-off') or (ident == 'apply_safe' and plan is not None):
            continue
        value = next_actions._number(value)
        unpriced_plan = ident == 'apply_safe' and report['has_plan_items']
        if (value is not None and value > 0) or unpriced_plan:
            lines.append(_line(ident, ident, label, value if value and value > 0 else None, bound, how))
    taken = {line['pool'] for line in lines}
    lines += _record_lines(facade, now, taken | ({'window'} if 'apply_safe' in taken else set()))
    # Unpriced lines go last: never ranked by a value nobody computed.
    lines.sort(key=lambda line: (line['usd_month'] is None, -(line['usd_month'] or 0), line['id']))
    pools = {}
    for line in lines:
        if line['usd_month'] is not None and line['pool'] not in UNCOUNTED_POOLS:
            pools[line['pool']] = pools.get(line['pool'], 0.0) + line['usd_month']
    chosen, total = _pick(pools)
    for number, line in enumerate(lines, 1):
        line['n'] = number
        line['in_total'] = line['usd_month'] is not None and line['pool'] in chosen
    for line in lines:
        line['overlaps'] = [] if line['in_total'] or line['usd_month'] is None else [
            other['n'] for other in lines
            if other['in_total'] and frozenset((line['pool'], other['pool'])) in OVERLAPS]
    counted = [line for line in lines if line['in_total']]
    return {'schema': 1, 'as_of': report.get('as_of'), 'estimated': True, 'window_days': 30,
            'lines': lines, 'total_usd_month': round(total, 2),
            'total_is_upper': any(line['bound'] == 'upper' for line in counted)}


def _usd(value):
    # Cents below $10, so small lines do not all read $0.
    return ('${:,.2f}' if value < 10 else '${:,.0f}').format(value)


def render(result):
    """One text line per change, then the total."""
    lines = result['lines']
    if not lines:
        return []
    out = ['What to change, worth per month at API prices. Every figure is an estimate from your last 30 days.']
    for line in lines:
        if line['usd_month'] is None:
            amount = 'not priced'
        else:
            amount = ('est. up to ' if line['bound'] == 'upper' else 'est. ') + _usd(line['usd_month'])
        note = ''
        if line['overlaps']:
            note = ' (same dollars as {}, not in the total)'.format(
                ', '.join('#{}'.format(n) for n in line['overlaps'][:3])
                + (' and more' if len(line['overlaps']) > 3 else ''))
        elif line['usd_month'] is not None and not line['in_total']:
            note = ' (not in the total)'
        out.append('{:>3}. {}  {}. {}{}'.format(line['n'], amount, line['label'], line['how'], note))
    counted = sum(1 for line in lines if line['in_total'])
    if counted:
        out.append('Counting each dollar once: est. {}{}/mo from {} of {} lines.'.format(
            'up to ' if result['total_is_upper'] else '', _usd(result['total_usd_month']), counted, len(lines)))
    return out
