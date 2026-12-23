"""Read Claude transcripts for skill-list and MCP prefix opportunities.

Character counts describe text observed in transcripts. Tokens are an
approximation, not provider billing. Missing evidence never becomes a saving.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import pickle
import re
import statistics
import sys
import time
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path


def _server(name):
    if not isinstance(name, str) or not name.startswith('mcp__'):
        return None
    parts = name.split('__', 2)
    return parts[1] if len(parts) == 3 and parts[1] else None


def _normalize(name):
    return re.sub(r'[^A-Za-z0-9_-]', '_', name)


def _time(value):
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed
    except (AttributeError, ValueError, TypeError):
        return None


# Per-file events keyed by (path, mtime_ns, size). A dashboard build asks for
# this check more than once; an unchanged transcript is read only the first
# time, and a file that grew is read again on its own. Entries hold only the
# small records the check needs (sizes, stamps, hashed call ids), never transcript text.
# They stay packed: as objects, a month of them held hundreds of MB until the build ended.
_EVENTS = {}
_EVENTS_MAX = 20000
_TAGS = ('"tool_use"', '"skill_listing"', '"deferred_tools_delta"', '"mcp_instructions_delta"', '"cwd"',
         '"input_schema"', '"inputSchema"', 'mcp__', '"tool_result"')


def _call(call_id):
    """Call ids are only compared with each other: keep a hash, not the id."""
    if not isinstance(call_id, str) or not call_id:
        return call_id
    return hashlib.sha256(call_id.encode('utf-8', 'surrogatepass')).hexdigest()[:32]


def _delta(kind, a):
    """What one tools/instructions delta adds, as (error type, mismatch, adds)."""
    names = a.get('addedNames') or []
    values = a.get('addedLines' if kind == 'deferred_tools_delta' else 'addedBlocks') or []
    try:
        if kind == 'deferred_tools_delta':
            adds = []
            for value in values:
                if isinstance(value, str):
                    name = value.split(None, 1)[0] if value.strip() else ''
                    if _server(name):
                        adds.append((name, len(value)))
            return None, False, adds
        if len(names) == len(values):
            return None, False, [(n, len(v)) for n, v in zip(names, values)
                                 if isinstance(n, str) and isinstance(v, str)]
        return None, True, []
    except Exception as exc:  # replayed only when the delta is in the window
        return type(exc), False, []


def _tagged(stream, collector=None):
    """The text lines that hold a tag. Filtering happens on bytes (every tag is
    ASCII), so the transcript text nobody reads is never decoded."""
    tags = tuple(tag.encode('ascii') for tag in _TAGS[:-1])
    for raw in stream:
        # A plain message can be the only evidence of the project's directory.
        if not any(tag in raw for tag in tags) and not (
                (collector is None or collector.pending) and b'"tool_result"' in raw):
            continue
        line = raw.decode('utf-8', errors='replace')
        if '\r' not in line:
            yield line
            continue
        # Text mode also ends a line at a bare carriage return.
        for part in line.replace('\r\n', '\n').replace('\r', '\n').split('\n'):
            if any(tag in part for tag in _TAGS):
                yield part


def _read_events(source):
    """One pass over a transcript: the records scan() weighs against `now`."""
    from .schema_cost import Collector
    collector = Collector()
    ev = {'bad': False, 'error': False, 'listings': [], 'ops': [], 'calls': []}
    try:
        with source.open('rb') as stream:
            for line in _tagged(stream, collector):
                try:
                    record = json.loads(line)
                except (ValueError, TypeError):
                    ev['bad'] = True
                    continue
                if not isinstance(record, dict):
                    continue
                stamp = _time(record.get('timestamp'))
                collector.read(record, stamp)
                a = record.get('attachment') or {}
                if not isinstance(a, dict):
                    continue
                kind = a.get('type')
                if kind == 'skill_listing' and a.get('isInitial') and isinstance(a.get('content'), str):
                    ev['listings'].append((stamp, len(a['content']), a.get('skillCount')))
                if kind in ('deferred_tools_delta', 'mcp_instructions_delta'):
                    ev['ops'].append((stamp, kind, a.get('removedNames') or []) + _delta(kind, a))
                if record.get('type') != 'assistant':
                    continue
                message = record.get('message') or {}
                content = message.get('content') if isinstance(message, dict) else []
                if not isinstance(content, list):
                    continue
                for item in content:
                    if not isinstance(item, dict) or item.get('type') != 'tool_use':
                        continue
                    server = _server(item.get('name'))
                    if server:
                        ev['calls'].append((stamp, _call(item.get('id')), _normalize(server)))
    except OSError:
        ev['error'] = True
    ev['surface'] = collector.finish()
    return ev


def _events(source, cache=None):
    try:
        st = os.stat(source)
        key = (str(source), st.st_mtime_ns, st.st_size)
    except OSError:
        key = None
    if key is not None and key in _EVENTS:
        if cache is not None:
            cache.seen(source)  # still listed: a full pass must not forget it
        return pickle.loads(zlib.decompress(_EVENTS[key]))
    ev = cache.get(*key) if cache is not None and key is not None else None
    if ev is None:
        ev = _read_events(source)
        if cache is not None and key is not None:
            cache.put(*key, ev)
    if key is not None and not ev['error']:
        if len(_EVENTS) >= _EVENTS_MAX:
            _EVENTS.clear()
        _EVENTS[key] = zlib.compress(pickle.dumps(ev, pickle.HIGHEST_PROTOCOL), 1)
    return ev


def scan(paths, budget=None, now=None, days=30, cache=None, project=None, scoped=False):
    from . import schema_cost, report_work, usage_evidence
    history, listed, scoped_samples, looked_up = {}, set(), {}, set()
    unmatched = dict(calls=0, bytes=0, tokens=0)
    unmatched_in_window = False
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(days=days)
    week = now - timedelta(days=7)
    listing, samples, used = [], {}, set()
    used_keys, looked_up_keys = set(), set()
    incomplete = False
    for path in paths:
        path = Path(path)
        tools, instructions = {}, {}
        # Scope call-id dedup per session (and per server), so a call id reused
        # across sessions can never suppress a second MCP server.
        seen_calls = set()
        local = project is not None and not path.is_symlink() and path.parent.resolve() == project
        files = [path] + sorted((path.parent / path.stem / 'subagents').glob('*.jsonl'))
        for source in files:
            report_work.checkpoint()
            ev = _events(source, cache)
            incomplete = incomplete or ev['bad'] or ev['error']
            # A lookup, multi-server result, resource read, or MCP prompt is
            # evidence against disabling the server across the full window.
            for stamp, kind, name, _, _ in ev.get('surface', ()):
                in_win = stamp is None or cutoff <= stamp <= now
                if not in_win:
                    continue
                if kind in ('lookup', 'server_hint'):
                    looked_up.add(name)
                    mk = usage_evidence.mcp_match_key(name)
                    if mk:
                        looked_up_keys.add(mk)
                elif kind == 'miss' and name == 'unknown':
                    unmatched_in_window = True
            if source == path:
                local = local and schema_cost.same_directory(ev.get('surface', ()))
                if local:
                    costs, names, missed = schema_cost.summarize(ev.get('surface', ()), week, now)
                    for server, row in costs.items():
                        history.setdefault(server, []).append(row)
                    listed.update(names)
                    for field in unmatched:
                        unmatched[field] += missed[field]
                for stamp, size, count in ev['listings']:
                    if stamp is not None and week <= stamp <= now:
                        listing.append((size, count))
                        break
                for stamp, kind, removed, error, mismatch, adds in ev['ops']:
                    if stamp is None or not week <= stamp <= now:
                        continue
                    target = tools if kind == 'deferred_tools_delta' else instructions
                    for name in removed:
                        target.pop(name, None)
                    if error is not None:
                        raise error()
                    if mismatch:
                        incomplete = True
                    for name, size in adds:
                        target[name] = size
            for stamp, call_id, server in ev['calls']:
                if stamp is None or cutoff <= stamp <= now:
                    mk = usage_evidence.mcp_match_key(server)
                    call_key = (call_id, mk or server) if call_id else None
                    if not call_key or call_key not in seen_calls:
                        used.add(server)
                        if mk:
                            used_keys.add(mk)
                    if call_key:
                        seen_calls.add(call_key)
        session = {}
        for name, size in tools.items():
            server = _server(name)
            if server:
                session.setdefault(_normalize(server), [0, 0])[0] += size
        for name, size in instructions.items():
            session.setdefault(_normalize(name), [0, 0])[1] += size
        for server, sizes in session.items():
            samples.setdefault(server, []).append(sizes)
            if local:
                scoped_samples.setdefault(server, []).append(sizes)
    median = int(statistics.median(size for size, _ in listing)) if listing else None
    try:
        budget = int(budget)
        if budget <= 0:
            budget = None
    except (TypeError, ValueError, OverflowError):
        budget = None
    at_cap = None if median is None or budget is None else median >= budget * .98
    basis = 'configured budget' if at_cap is not None else 'unknown'
    if at_cap is None and median:
        plateau = [(size, count) for size, count in listing if abs(size - median) <= median * .01 and isinstance(count, int) and count > 0]
        counts = [count for _, count in plateau]
        if len(counts) >= 5 and max(counts) >= min(counts) * 1.1:
            at_cap, basis = True, 'observed plateau'
    protected_keys = used_keys | looked_up_keys
    unused = []
    if not incomplete and not unmatched_in_window:
        for server in sorted(samples):
            mk = usage_evidence.mcp_match_key(server)
            if server in used or server in looked_up or (mk and mk in protected_keys):
                continue
            rows = samples[server]
            tool = int(statistics.median(r[0] for r in rows))
            instruction = int(statistics.median(r[1] for r in rows))
            unused.append({'server': server, 'tool_chars': tool, 'instruction_chars': instruction,
                           'estimated_tokens_per_call': (tool + instruction) // 4, 'sessions': len(rows)})
    extra = {}
    if scoped or project is not None:
        surface = schema_cost.compare(history, unmatched)
        connectors = []
        for name, row in sorted(surface.items()):
            mk = usage_evidence.mcp_match_key(name)
            if (name in used or (mk and mk in used_keys) or row['used'] or row['incomplete'] or row['lookup_calls']
                    or unmatched['calls'] or unmatched_in_window or incomplete):
                row['net_context_tokens'] = None if row['loading'] != 'deferred' else 0
                continue
            if (name in looked_up or (mk and mk in looked_up_keys)
                    or any(sample['incomplete'] or sample['used'] for sample in history[name])):
                continue  # Keep measured comparisons, including negative savings, visible.
            instructions = scoped_samples.get(name)
            extra_tokens = int(statistics.median(r[1] for r in instructions)) // 4 if instructions else 0
            connectors.append(dict(server=name, estimated_tokens_per_call=row['prefix_tokens'] + extra_tokens))
        extra = dict(schema_costs=surface, unmatched_lookups=unmatched,
                     listed_skills=sorted(listed), project_connectors=connectors)
    return {**extra, 'listing': {'median_chars': median, 'samples': len(listing), 'budget_chars': budget, 'at_cap': at_cap, 'basis': basis},
            'unused_connectors': unused, 'incomplete': incomplete}


def from_facade(facade, days=30):
    if facade.detect_runtime() != 'claude':
        return {'listing': {'at_cap': None}, 'unused_connectors': [], 'incomplete': False}
    budget = os.environ.get('SLASH_COMMAND_TOOL_CHAR_BUDGET')
    if not budget:
        try:
            settings = json.loads((facade.CLAUDE_DIR / 'settings.json').read_text(encoding='utf-8'))
            budget = (settings.get('env') or {}).get('SLASH_COMMAND_TOOL_CHAR_BUDGET')
        except (OSError, ValueError, TypeError, AttributeError):
            pass
    from . import run_memo, schema_cost
    project = schema_cost.project_folder(facade)
    key = (str(budget), days, str(project), str(facade.CLAUDE_DIR), str(facade.SNAPSHOT_DIR))
    return copy.deepcopy(run_memo.for_a_minute('product-scan', key, lambda: _scan_stored(facade, budget, days, project)))


def _scan_stored(facade, budget, days, project):
    """One scan over the per-file records kept on disk."""
    from . import connector_cache
    cache, complete = connector_cache.Cache(facade.SNAPSHOT_DIR, __file__), False
    for path in cache.skipped:
        print(f'Token Optimizer: left alone, not its connector cache: {path}', file=sys.stderr)
    try:
        paths = [row[0] for row in facade._find_all_jsonl_files(days=days)]
        result = scan(paths, budget=budget, days=days, cache=cache, project=project, scoped=True)
        complete = bool(cache.used) and not result.get('incomplete')
        return result
    except (OSError, ValueError, TypeError):
        return {'listing': {'at_cap': None}, 'unused_connectors': [], 'incomplete': True}
    finally:
        # The listing kept every transcript stamped since its own, earlier cutoff.
        cache.finish(complete, time.time_ns() - days * 86_400 * 10**9)


def listing_message(check):
    state = check['listing']
    if state.get('at_cap'):
        prefix = 'Skill listing appears at its budget (stable listing despite changing skill counts). ' if state.get('basis') == 'observed plateau' else 'Skill listing is at its character budget. '
        return (prefix + 'Archiving skills frees ~0 tokens while the cap holds; '
                'lower SLASH_COMMAND_TOOL_CHAR_BUDGET for shorter descriptions and weaker triggering.')
    if state.get('at_cap') is None:
        return 'Skill-list savings unknown: the effective character budget or transcript listing was not observed.'
    return 'Skill listing is below the observed character budget; archive savings require a before/after measurement.'


def connector_message(check):
    if check.get('incomplete'):
        return 'Unused connectors unknown: some transcript records could not be read.'
    rows = check['unused_connectors']
    if not rows:
        return 'No observed connector qualifies as unused in readable transcripts from the last 30 days.'
    return 'No calls in the last 30 days (observed transcripts; median prefix in recent sessions where present): ' + '; '.join(
        '{}: ~{} tokens per call ({} tool chars, {} instruction chars)'.format(
            r['server'], r['estimated_tokens_per_call'], r['tool_chars'], r['instruction_chars']) for r in rows)


def quick_win(facade, components, skills, check):
    try:
        trends = facade._collect_trends_data(days=30) or {}
        names = set(skills.get('names', []))
        unused = {n for n in trends.get('skills', {}).get('never_used', [])
                  if n in names and not facade._is_own_tool_skill(n)}
        if len(unused) >= 3:
            detail = listing_message(check)
            return {'action': 'Review skills not invoked in the window', 'savings': 0,
                    'detail': detail, 'extend': 'Savings require an observed listing change.'}
    except Exception:
        pass
    return None


def coach_patterns(check):
    return [
        {'name': 'Skill listing budget', 'severity': 'info', 'detail': listing_message(check),
         'fix': 'Review listing evidence before changing skills.', 'savings': 'Not priced'},
        {'name': 'Unused connectors', 'severity': 'info', 'detail': connector_message(check),
         'fix': 'Review whether observed unused connectors are still needed.', 'savings': 'Estimated prefix tokens only'},
    ]


def unused_savings(components, unused, check):
    if check is not None:
        return listing_message(check)
    measured = 0
    missing = 0
    for name in unused:
        try:
            value = int((components.get('skills_detail', {}).get(name) or {}).get('frontmatter_tokens') or 0)
        except (ValueError, TypeError, OverflowError):
            value = 0
        if value > 0:
            measured += value
        else:
            missing += 1
    if not measured:
        return 'Unknown: per-skill token measurements unavailable for the unused set'
    if missing:
        return '~{:,} tokens measured for the unused set ({} of {} lack per-skill measurement)'.format(measured, missing, len(unused))
    return '~{:,} tokens (measured descriptions of the {} unused skills)'.format(measured, len(unused))


def skill_recommendations(facade, components, trends, usage_basis):
    names = sorted(str(n) for n in (trends or {}).get('skills', {}).get('never_used', [])
                   if not facade._is_own_tool_skill(n))
    if len(names) < 2 and (trends or components.get('skills', {}).get('count', 0) <= 10):
        return []
    display = ', '.join(facade._strip_ansi(n) for n in names[:8]) if names else 'Review installed skills.'
    return ['Review skills not invoked (' + usage_basis + '): ' + display + facade._skill_slim_clause(0, 'claude') +
            '  Archive (harder step) only skills you no longer need. Measure the resulting listing change.']
