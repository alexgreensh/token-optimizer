"""Project-local tool surface measurements. Never store descriptions, arguments or results."""
import hashlib
import json
import os
import re
from collections import defaultdict
from pathlib import Path

from token_estimate import estimate_tokens

KINDS = ('menu', 'remove', 'schema', 'lookup', 'loaded', 'reference', 'miss', 'called', 'listed', 'cwd', 'server_hint')
_TOOL = re.compile(r'mcp__[A-Za-z0-9_.:-]+?__[A-Za-z0-9_.:-]+\Z')
_RESOURCE_TOOLS = frozenset(('ListMcpResourcesTool', 'ReadMcpResourceTool', 'list_mcp_resources', 'read_mcp_resource'))
_SERVER_SAFE = re.compile(r'[A-Za-z0-9_][A-Za-z0-9_.:@-]{0,127}\Z')


def server(name):
    if isinstance(name, str) and _TOOL.fullmatch(name):
        return name.split('__', 2)[1]
    return None


def _text(block):
    return json.dumps(block, ensure_ascii=False, separators=(',', ':'))


def _size(value):
    return len(value.encode('utf-8', 'replace')), estimate_tokens(value)


def _schema(tool):
    return (isinstance(tool, dict) and server(tool.get('name'))
            and isinstance(tool.get('input_schema', tool.get('inputSchema')), dict))


class Collector:
    """Join ToolSearch calls to actual results within one transcript, before caching."""
    def __init__(self):
        self.events = []
        self.pending = {}
        self.seen = set()
        self.directories = set()

    def read(self, record, stamp):
        def add(kind, name, text=''):
            self.events.append((stamp, kind, name, *_size(text)))

        cwd = record.get('cwd')
        if isinstance(cwd, str) and cwd not in self.directories:
            self.directories.add(cwd)
            add('cwd', hashlib.sha256(os.fsencode(cwd)).hexdigest())
        attachment = record.get('attachment')
        if isinstance(attachment, dict):
            kind = attachment.get('type')
            if kind == 'skill_listing' and attachment.get('isInitial'):
                content = attachment.get('content')
                if isinstance(content, str):
                    for name in re.findall(r'(?m)^\s*(?:[-*] )?/?([\w.-]+)(?=:\s)', content):
                        add('listed', name)
            if kind == 'deferred_tools_delta' and isinstance(attachment.get('addedLines', []), list):
                for name in attachment.get('removedNames') or ():
                    if server(name):
                        add('remove', name)
                for line in attachment.get('addedLines') or ():
                    if isinstance(line, str) and line.strip():
                        name = line.split(None, 1)[0]
                        if server(name):
                            add('menu', name, line)
        for obj in (record, record.get('message'), record.get('request'), attachment):
            if not isinstance(obj, dict) or not isinstance(obj.get('tools'), list):
                continue
            for tool in obj['tools']:
                if _schema(tool) and not tool.get('defer_loading'):
                    add('schema', tool['name'], _text(tool))

        message = record.get('message')
        if record.get('type') == 'user':
            from . import usage_evidence
            for cmd_name, _ in usage_evidence.extract_slash_commands(record):
                srv = usage_evidence.mcp_server_from_tool(cmd_name)
                if srv and _SERVER_SAFE.fullmatch(srv):
                    add('server_hint', srv)
        if not isinstance(message, dict) or not isinstance(message.get('content'), list):
            return
        for item in message['content']:
            if not isinstance(item, dict):
                continue
            kind = item.get('type')
            if kind == 'tool_use' and record.get('type') == 'assistant':
                name, ident = item.get('name'), item.get('id')
                inp = item.get('input') if isinstance(item.get('input'), dict) else {}
                if server(name):
                    add('called', name)
                elif name in _RESOURCE_TOOLS:
                    rsrv = inp.get('server') or inp.get('server_name')
                    if isinstance(rsrv, str) and _SERVER_SAFE.fullmatch(rsrv.strip()):
                        add('server_hint', rsrv.strip())
                elif name in ('ToolSearch', 'tool_search_tool_regex', 'tool_search_tool_bm25'):
                    q = inp.get('query') or inp.get('pattern') or ''
                    if isinstance(q, str):
                        for m in re.finditer(r'\bmcp__([A-Za-z0-9_.:-]+?)__[A-Za-z0-9_.:-]+', q):
                            if _SERVER_SAFE.fullmatch(m.group(1)):
                                add('server_hint', m.group(1))
                    if not isinstance(ident, str) or not ident:
                        add('miss', 'unknown', _text(item))
                    elif ident not in self.seen:
                        self.seen.add(ident)
                        self.pending[ident] = (stamp, _size(_text(item)))
            if kind != 'tool_result' or record.get('type') != 'user':
                continue
            ident = item.get('tool_use_id')
            if not isinstance(ident, str) or ident not in self.pending:
                continue
            _, cost = self.pending.pop(ident)
            content = item.get('content')
            blocks = content if isinstance(content, list) else []
            found = {}
            for block in blocks:
                if not isinstance(block, dict):
                    continue
                if _schema(block):
                    found[block['name']] = block
                elif block.get('type') == 'tool_reference' and server(block.get('tool_name')):
                    found.setdefault(block['tool_name'], None)
            owners = {server(name) for name in found}
            owners.discard(None)
            # Multi-server ToolSearch results still prove lookup/use of every returned server.
            for o in sorted(owners):
                if _SERVER_SAFE.fullmatch(o):
                    add('server_hint', o)
            matched = len(owners) == 1 and not item.get('is_error')
            owner = owners.pop() if matched else 'unknown'
            size, tokens = _size(_text(item))
            self.events.append((stamp, 'lookup' if matched else 'miss', owner,
                                cost[0] + size, cost[1] + tokens))
            if matched:
                for name, block in found.items():
                    add('loaded' if block else 'reference', name, _text(block) if block else '')

    def finish(self):
        for stamp, (size, tokens) in self.pending.values():
            self.events.append((stamp, 'miss', 'unknown', size, tokens))
        return self.events


def summarize(events, week, now):
    """Latest observed session per server. Charge every lookup, including failures."""
    totals = defaultdict(lambda: [0, 0])
    menu, schemas, loaded, refs, calls = {}, {}, set(), set(), set()
    counts = defaultdict(int)
    last = {}
    listed = set()
    for stamp, kind, name, size, tokens in events:
        if stamp is None or not week <= stamp <= now:
            continue
        if kind == 'listed':
            listed.add(name)
            continue
        if kind == 'server_hint':
            continue
        if kind in ('lookup', 'miss'):
            counts[name] += 1
            totals[name][0] += size
            totals[name][1] += tokens
            continue
        owner = server(name)
        if not owner:
            continue
        last[owner] = max(stamp, last.get(owner, stamp))
        if kind == 'remove':
            menu.pop(name, None)
        elif kind == 'menu':
            menu[name] = (size, tokens)
        elif kind == 'schema':
            schemas[name] = (size, tokens)
        elif kind == 'loaded':
            loaded.add(name)
        elif kind == 'reference':
            refs.add(name)
        elif kind == 'called':
            calls.add(name)

    result = {}
    for owner, stamp in last.items():
        names = {n for n in menu.keys() | schemas.keys() if server(n) == owner}
        if not names:
            continue
        deferred = names & menu.keys()
        eager = names - deferred
        costs = [menu[n] if n in deferred else schemas[n] for n in names]
        # A reference has no schema text. Price it only when we also saw its definition.
        missing = (refs - loaded - schemas.keys()) & names
        expanded = (refs | calls) & deferred & schemas.keys() - loaded
        unknown = bool(missing or counts.get('unknown') or ((calls & deferred) - loaded - schemas.keys()))
        result[owner] = dict(observed_at=stamp.isoformat(), tools=len(names),
            inventory=hashlib.sha256(json.dumps(sorted(names)).encode()).hexdigest(),
            loading='mixed' if eager and deferred else 'deferred' if deferred else 'eager',
            prefix_bytes=sum(c[0] for c in costs), prefix_tokens=sum(c[1] for c in costs),
            lookup_calls=counts[owner], lookup_bytes=totals[owner][0], lookup_tokens=totals[owner][1],
            loaded_bytes=sum(schemas[n][0] for n in expanded),
            loaded_tokens=sum(schemas[n][1] for n in expanded), incomplete=unknown,
            used=bool(names & calls), cache_cost=None)
    return result, listed, dict(calls=counts['unknown'], bytes=totals['unknown'][0], tokens=totals['unknown'][1])


def same_directory(events):
    expected = hashlib.sha256(os.fsencode(str(Path.cwd().resolve()))).hexdigest()
    return {name for _, kind, name, _, _ in events if kind == 'cwd'} == {expected}


def compare(history, unmatched):
    """Compare only the same server and tool set. A difference is not booked savings."""
    rows = {}
    for name, samples in history.items():
        latest = max(samples, key=lambda row: row['observed_at'])
        row = dict(latest)
        rows[name] = row
        row['net_context_tokens'] = 0 if latest['loading'] == 'deferred' else None
        if (unmatched['calls'] or latest['loading'] != 'eager' or
                any(s['incomplete'] or s['used'] for s in samples)):
            continue
        trials = [s for s in samples if s['loading'] == 'deferred'
                  and s['inventory'] == latest['inventory']]
        if trials:
            # Use the most expensive observed deferred session, including all searches.
            cost = max(s['prefix_tokens'] + s['lookup_tokens'] + s['loaded_tokens'] for s in trials)
            row['net_context_tokens'] = latest['prefix_tokens'] - cost
    return rows


def project_folder(facade):
    try:
        base = facade.CLAUDE_DIR.resolve(strict=True) / 'projects'
        expected = base / facade._encode_project_dir_name(str(Path.cwd().resolve()))
        if not base.is_symlink() and not expected.is_symlink() and expected.is_dir():
            return expected
    except (AttributeError, OSError, RuntimeError):
        pass
    return None


def observed_components(components, check):
    """Replace the static configuration estimate only on transcript-aware reports."""
    mcp = components.get('mcp_tools') or {}
    if 'server_names' not in mcp or not check or 'schema_costs' not in check:
        return components
    rows = applicable(mcp, check)
    mode = {r['loading'] for r in rows.values()}
    return dict(components, mcp_tools=dict(mcp, schema_costs=rows,
        tokens=sum(r['prefix_tokens'] for r in rows.values()),
        tool_count_estimate=sum(r['tools'] for r in rows.values()),
        unknown_servers=len(mcp['server_names']) - len(rows),
        loading_mode=next(iter(mode)) if len(mode) == 1 else 'mixed' if rows else 'unknown',
        note='Observed tool bytes, estimated tokens. Unobserved servers excluded.'))


def applicable(inventory, check):
    if check.get('incomplete') or inventory.get('sources_skipped'):
        return {}
    from . import usage_evidence
    out = {}
    costs = check.get('schema_costs', {}) or {}
    costs_by_key = {}
    for k, v in costs.items():
        mk = usage_evidence.mcp_match_key(k)
        if mk:
            costs_by_key.setdefault(mk, []).append(v)
    ambiguous = set(inventory.get('ambiguous_servers', ()))
    ambiguous_keys = {usage_evidence.mcp_match_key(a) for a in ambiguous if isinstance(a, str)}
    for name in inventory.get('server_names', ()):
        key = re.sub(r'[^A-Za-z0-9_-]', '_', name)
        mk = usage_evidence.mcp_match_key(name)
        if key in ambiguous or (mk and mk in ambiguous_keys):
            continue
        row = costs.get(key)
        if row is None and mk and len(costs_by_key.get(mk, ())) == 1:
            row = costs_by_key[mk][0]
        if row:
            out[name] = row
    return out


def recommendation(facade, inventory, rows):
    """Suggest a reversible trial only after observing both modes on this project."""
    from tool_search_diagnostic import diagnose_tool_search
    settings, _, valid = facade._read_settings_json_checked()
    if not valid or not isinstance(settings, dict):
        return ''
    env = settings.get('env') or {}
    if not isinstance(env, dict) or not isinstance(settings.get('mcpServers'), dict):
        return ''
    diagnostic = diagnose_tool_search(os.environ, settings)
    if (diagnostic and diagnostic[0] != 'OK') or any(
            os.getenv(k) or env.get(k) for k in ('ANTHROPIC_BASE_URL', 'CLAUDE_CODE_DISABLE_MCP_DEFERRED')):
        return ''
    for name, row in sorted(rows.items(), key=lambda pair: -(pair[1].get('net_context_tokens') or 0)):
        net = row.get('net_context_tokens')
        entry = (settings.get('mcpServers') or {}).get(name)
        if (not net or not re.fullmatch(r'[a-zA-Z0-9._-]+', name) or row['used'] or row['incomplete'] or row['loading'] != 'eager'
                or not isinstance(entry, dict) or entry.get('alwaysLoad')
                or inventory.get('server_sources', {}).get(name) != str(facade.SETTINGS_PATH) + ':mcpServers'):
            continue
        text = f' Test Tool Search for {name} in this project. Deferral used ~{net} fewer context tokens after lookups. Revert on a missed tool.'
        if net > estimate_tokens(text):
            return text
    return ''


def advice(inventory, check, facade=None):
    rows = applicable(inventory, check)
    if not rows:
        return 'MCP schema cost unknown for this project. No savings credited.'
    menu = sum(r['prefix_tokens'] for r in rows.values())
    extra = sum(r['lookup_tokens'] + r['loaded_tokens'] for r in rows.values())
    missed = check.get('unmatched_lookups', {})
    trial = recommendation(facade, inventory, rows) if facade is not None else ''
    suffix = ' Some lookup costs are unknown.' if any(r['incomplete'] for r in rows.values()) else ''
    return (f'MCP in this project, latest observed sessions for {len(rows)} servers. '
            f'~{menu} prefix tokens and ~{extra} lookup and loading tokens. '
            f'{missed.get("calls", 0)} unmatched lookups (~{missed.get("tokens", 0)} tokens). '
            'Cache billing unknown.' + suffix + trial)
