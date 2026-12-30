"""Preview, approve and reverse scope-bound cleanup actions."""
import hashlib
import hmac
import json
import os
import argparse
import sys
import tempfile
import uuid
from datetime import datetime, timedelta

from . import cleanup_targets as targets
from . import (
    autocompact_advice,
    limit_units,
    own_price_card,
    prefix_cost,
    structural_ledger,
    transcript_product,
    usage_coverage,
    usage_evidence,
)


def _load_prefix_defer():
    """Load opt-in MCP deferral helper lazily (kept outside _measure/ hook sources)."""
    scripts_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import prefix_defer  # noqa: PLC0415
    return prefix_defer


def _load_instruction_levers():
    """Load zero-loss instruction dedupe & skill-listing trim helper lazily."""
    scripts_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import prefix_instruction_levers  # noqa: PLC0415
    return prefix_instruction_levers


def _load_mcp_stability():
    """Load per-user MCP cache-stability helper lazily (off hook hot paths)."""
    scripts_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import mcp_cache_stability  # noqa: PLC0415
    return mcp_cache_stability


def _old_enough(path):
    from . import instruction_reach
    try:
        return instruction_reach.changed_at(path.lstat()) <= (datetime.now() - timedelta(days=30)).timestamp()
    except OSError:
        return False


def _price_prefix(facade, activity, tokens):
    total = 0.0
    for model, count in activity['requests_by_model'].items():
        card = limit_units._resolve_card(facade, model)
        if not card or card.get('cache_read') is None or card.get('input') is None:
            return None
        write = card.get('cache_write_1h', card['input'] * 2)
        total += tokens * (count * card['cache_read'] + activity['writes_events_by_model'].get(model, 0) * write) / 1000000
    return total if activity['requests_by_model'] else None


def _live_usage(facade, cutoff):
    """Check current transcripts too, so an outdated database cannot hide a use.

    Fail-closed: returns None if any transcript is missing, unreadable, or
    marked incomplete.
    """
    info = usage_coverage.scan_live_usage(facade, cutoff, days=30)
    if info is None:
        return None
    return info['used'], info['tools']


_DEFAULT_LIVE_USAGE = _live_usage


def _mcp_binding(path, raw):
    """Keep existing approvals and receipts bound to the resolved file and bytes."""
    return hashlib.sha256(os.fsencode(path) + b'\0' + raw).hexdigest()


def link_plan(facade, name):
    """Broken links have no savings credit and require individual selection."""
    scope, data = targets.snapshot(facade)
    target = targets.skill_target(facade, name, scope, data, targets.dependencies(facade, data), broken=True)
    if not target:
        raise ValueError('Unverified or reconnected link')
    items = [dict(id='broken_link:' + name, kind='broken_link', target_scope=target,
                  label='Archive only this link: ' + target['path'], net_usd_month=None,
                  basis='Target unavailable. Check for a disconnected volume before approving.')]
    return {'items': items, 'token': plan_token(items), 'total_net_usd_month': 0}


def build_plan(facade):
    """Build an advisory plan using only locally recorded evidence."""
    now = datetime.now()
    items = []
    try:
        scope, data = targets.snapshot(facade)
    except targets.MissingSettings:
        # Config-only forecasts still work before the host creates settings.json.
        return _finish_plan(facade, now, items, None,
                            'Preview only. Run again after settings.json exists to approve changes.')
    components = facade.measure_components()
    management = facade._collect_management_data(components=components)
    conn = facade._open_trends_db_readonly(timeout=1.0)
    try:
        activity = prefix_cost._ledger_activity(facade, conn, 30)
        db_cov = usage_coverage.db_observed_history(conn, days=30, now=now)
        cutoff = (now - timedelta(days=30)).date().isoformat()
        used = {row[0] for row in conn.execute('SELECT DISTINCT skill FROM ' + own_price_card.own_table(facade, conn, 'skill_daily') + ' WHERE date >= ? AND invocations > 0', (cutoff,))}
        metrics = conn.execute('SELECT daily_metrics_json FROM session_log WHERE COALESCE(last_activity_day,date) >= ? ' + own_price_card.own_rows_sql(facade), (cutoff,)).fetchall()
        tools = set()
        tools_known = bool(metrics)
        for (raw,) in metrics:
            try:
                days = json.loads(raw)
                if not isinstance(days, dict):
                    raise ValueError('missing metrics')
                for day, values in days.items():
                    if day >= cutoff:
                        if not isinstance(values, dict) or not isinstance(values.get('tool_calls'), dict):
                            raise ValueError('missing tool calls')
                        tools.update(name for name, count in values['tool_calls'].items() if count)
            except (ValueError, TypeError, AttributeError):
                tools_known = False
    finally:
        conn.close()

    if _live_usage is _DEFAULT_LIVE_USAGE:
        live_info = usage_coverage.scan_live_usage(facade, cutoff, days=30)
    else:
        live = _live_usage(facade, cutoff)
        live_info = None if live is None else {
            'used': set(live[0]),
            'tools': set(live[1]),
            'mcp_servers': set(),
            'observed_days': [],
            'earliest_day': None,
            'span_days': 0,
            'complete': True,
        }
    coverage = usage_coverage.assess_window_coverage(db_cov, live_info, days=30, now=now)
    live_mcp_keys = set()
    if live_info is None or not coverage['complete']:
        used = set((components.get('skills') or {}).get('names') or ())
        tools_known = False
    else:
        used.update(live_info['used'])
        tools.update(live_info['tools'])
        live_mcp_keys.update(usage_evidence.mcp_match_key(s) for s in live_info.get('mcp_servers', ()) if s)

    skill_info = components.get('skills') or {}
    observations = transcript_product.from_facade(facade, days=30)
    listing_eligible = (
        coverage['complete']
        and not observations.get('incomplete')
        and (observations.get('listing') or {}).get('at_cap') is False
    )
    used_dirs = usage_evidence.expand_used_skills(used, components)
    plugin_names = {name.split(':', 1)[-1] for name in (components.get('plugin_skills') or {}).get('names', [])}
    details = components.get('skills_detail') or {}
    inventory = []
    docs = targets.dependencies(facade, data)
    names = skill_info.get('names') or []
    listed = observations.get('listed_skills')
    for name in names if listing_eligible else ():
        if not targets._safe_name(name) or names.count(name) != 1 or name in used_dirs:
            continue
        alias = (skill_info.get('dir_to_name') or {}).get(name, name)
        if listed is not None and alias not in listed and name not in listed:
            continue
        path = facade.CLAUDE_DIR / 'skills' / name
        if not path.is_dir() or not _old_enough(path):
            continue
        tokens = int((details.get(name) or {}).get('frontmatter_tokens') or 0)
        if tokens <= 0:
            continue
        duplicate = name in plugin_names
        try:
            target = targets.skill_target(facade, name, scope, data, docs, duplicate=duplicate)
        except (OSError, ValueError):
            continue
        if target:
            inventory.append(dict(name=name, kind='skill', tokens=tokens, uses=0, duplicate=duplicate,
                                  usage_status=usage_coverage.STATE_COMPLETE_ZERO, target_scope=target))
    settings_old = _old_enough(facade.SETTINGS_PATH)
    unmatched_mcp = bool((observations.get('unmatched_lookups') or {}).get('calls'))
    if coverage['complete'] and tools_known and settings_old and not unmatched_mcp:
        connector_rows = {
            usage_evidence.mcp_match_key(item['server']): item
            for item in observations.get('project_connectors', [])
            if item.get('server')
        }
        called_keys = set(live_mcp_keys)
        for tool in tools:
            srv = usage_evidence.mcp_server_from_tool(tool)
            if srv:
                called_keys.add(usage_evidence.mcp_match_key(srv))
        for server in (management.get('mcp_servers') or {}).get('active', []):
            name = server.get('name')
            key = usage_evidence.mcp_match_key(name) if isinstance(name, str) else ''
            called = bool(key and key in called_keys)
            observed = connector_rows.get(key) if key else None
            tokens = int((observed or {}).get('estimated_tokens_per_call') or 0)
            if name and tokens > 0 and not called and not observations.get('incomplete'):
                target = targets.server_target(facade, name, scope, data, docs, components.get('mcp_tools', {}))
                if target and server.get('source') == 'local':
                    inventory.append(dict(name=name, kind='mcp_server', tokens=tokens, uses=0,
                                          usage_status=usage_coverage.STATE_COMPLETE_ZERO, target_scope=target))
    conn = facade._open_trends_db_readonly(timeout=1.0)
    try:
        report = prefix_cost.prefix_cost_report(
            facade, conn, days=30, inventory=inventory, coverage_complete=coverage['complete']
        )
    finally:
        conn.close()
    source_rows = {(row['kind'], row['name']): row for row in report['all_components']}
    for row in inventory if (coverage['complete'] and activity['total_requests'] > 0) else ():
        name, tokens = row['name'], row['tokens']
        evidence = source_rows.get((row['kind'], name))
        if not evidence or not evidence['unused_here']:
            continue
        tokens = evidence['tokens']
        kind = ('duplicate_skill' if row.get('duplicate') else 'unused_skill') if row['kind'] == 'skill' else 'unused_mcp'
        # Project observations cannot price every request across the profile.
        net = None if kind == 'unused_mcp' else _price_prefix(facade, activity, tokens)
        if net is not None and net <= 0:
            continue
        units_per_sess = prefix_cost.expected_units_per_session(facade, activity, tokens)
        basis = '0 uses in 30 observed days, ~{} tokens when present'.format(tokens)
        if units_per_sess is not None:
            basis += ', ~{:.1f} units/session'.format(units_per_sess)
        items.append({'id': kind + ':' + name, 'kind': kind, 'label': ('Archive skill ' if kind != 'unused_mcp' else 'Disable unused server ') + name,
                      'tokens_per_request': tokens, 'expected_units_per_session': units_per_sess,
                      'net_usd_month': net, 'own_cost_usd_month': 0.0,
                      'target_scope': row['target_scope'],
                      'basis': basis,
                      'undo': 'measure.py apply-safe --undo <receipt_id>', 'default_selected': True})
    mcp_used_tools = tools | {'mcp__{}__used'.format(k) for k in live_mcp_keys if k}
    if coverage['complete']:
        items.extend(_load_prefix_defer().plan_items(
            facade, scope, data, components, observations, mcp_used_tools, tools_known, activity, settings_old, targets, prefix_cost,
        ))
    _levers = _load_instruction_levers()
    already_planned_skills = {i['id'].split(':', 1)[1] for i in items if i['kind'] in ('duplicate_skill', 'unused_skill')}
    items.extend(_levers.plan_dedupe_items(facade, scope, activity, targets, prefix_cost))
    if coverage['complete']:
        items.extend(_levers.plan_skill_listing_items(
            facade, scope, data, components, observations, used_dirs, docs, activity, targets, prefix_cost, already_planned_skills,
        ))
    already_planned_servers = {i['id'].split(':', 1)[1] for i in items if i['kind'] in ('unused_mcp', 'defer_mcp')}
    if coverage['complete']:
        try:
            items.extend(_load_mcp_stability().plan_stabilize_items(
                facade, scope, data, components, mcp_used_tools, tools_known, targets, already_planned_servers,
            ))
        except Exception:
            pass
    kind_order = ('duplicate_skill', 'unused_skill', 'trim_skill_listing', 'dedupe_instructions',
                  'unused_mcp', 'stabilize_mcp', 'defer_mcp', 'enable_tool_search')
    items.sort(key=lambda item: (kind_order.index(item['kind']), item['id']))
    advice = autocompact_advice.recommend(facade)
    compact = autocompact_advice.plan_item(facade, advice) if advice and not advice.get('blocked') else None
    if compact:
        items.append(compact)
    return _finish_plan(facade, now, items, scope, advice['text'] if advice and advice.get('blocked') else None)


def _finish_plan(facade, now, items, scope, advice):
    for module in ('cold_guard', 'keepwarm_auto'):
        try:
            from importlib import import_module
            planner = getattr(import_module('.' + module, __package__), 'plan_item', None)
            item = planner(facade) if callable(planner) else None
            if isinstance(item, dict) and (item.get('net_usd_month') is None or float(item['net_usd_month']) > 0):
                items.append(item)
        except Exception:
            pass
    for item in items:
        if scope is None:
            item['default_selected'] = False
        else:
            item.setdefault('target_scope', scope)
            item.setdefault('default_selected', True)
    # The token approves what a plain yes applies; other offers are taken by name (--only).
    plan = {'schema': 2, 'generated_at': now.isoformat(), 'window_days': 30, 'items': items,
            'total_net_usd_month': sum(float(i['net_usd_month']) for i in items if i.get('net_usd_month') is not None),
            'token': plan_token([i for i in items if i['default_selected']]) if scope is not None else None}
    if advice:
        plan['advice'] = advice
    if scope is None:
        plan['preview_only'] = True
    return plan


def plan_token(items):
    """Bind approval to the actions, settings and displayed dollar precision."""
    fields = ('id', 'kind', 'tokens_per_request', 'model', 'per_model', 'current', 'target',
              'choice', 'config_path', 'target_scope', 'default_selected')
    selected = []
    for item in items:
        entry = {key: item.get(key) for key in fields}
        # New target scopes include both the path and the raw settings digest.
        if 'mcp_binding' in item:
            entry['mcp_binding'] = item['mcp_binding']
        for key in ('net_usd_month', 'own_cost_usd_month'):
            amount = item.get(key)
            entry[key] = round(float(amount), 2) if amount is not None else None
        selected.append(entry)
    payload = json.dumps(sorted(selected, key=lambda item: item['id']), sort_keys=True, separators=(',', ':'), allow_nan=False)
    return hashlib.sha256(payload.encode()).hexdigest()


def _fresh(facade, ids):
    if len(ids) == 1 and ids[0].startswith('broken_link:'):
        return link_plan(facade, ids[0].split(':', 1)[1])
    plan = build_plan(facade)
    if plan.get('preview_only'):
        raise ValueError('No settings snapshot to approve')
    return plan


def validate_token(facade, selected_ids, token):
    """Rebuild the plan and reject absent, changed, or duplicated selections."""
    if not isinstance(token, str) or not isinstance(selected_ids, (list, tuple)) or not selected_ids or len(set(selected_ids)) != len(selected_ids):
        return False
    try:
        items = _fresh(facade, selected_ids)['items']
        selected = [item for item in items if item['id'] in selected_ids]
        return len(selected) == len(selected_ids) and hmac.compare_digest(token, plan_token(selected))
    except (ValueError, TypeError, KeyError, NameError, AttributeError, OSError):
        return False


def _append_receipt(facade, receipt):
    path = facade.SNAPSHOT_DIR / 'apply_safe_receipts.jsonl'
    path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, 'O_NOFOLLOW', 0)
    flags |= getattr(os, 'O_BINARY', 0)
    fd = os.open(path, flags, 0o600)
    try:
        if hasattr(os, 'fchmod'):
            os.fchmod(fd, 0o600)
        from hook_state_markers import after_cut_line
        data = (after_cut_line(path) + json.dumps(receipt, sort_keys=True) + '\n').encode()
        if os.write(fd, data) != len(data):
            raise OSError('incomplete receipt')
        os.fsync(fd)
    finally:
        os.close(fd)


def _archive_paths(facade, name):
    parent = facade.CLAUDE_DIR / '_backups'
    try:
        return {str(p / name) for p in parent.iterdir() if p.is_dir() and p.name.startswith(facade.SKILL_ARCHIVE_DIR_PREFIXES) and ((p / name).exists() or (p / name).is_symlink())}
    except OSError:
        return set()


def _intent(facade, item, receipt_id):
    ident, kind = item['id'], item['kind']
    name = ident.split(':', 1)[1] if ':' in ident else ''
    row = {'id': ident, 'kind': kind, 'ok': False}
    if item.get('target_scope'):
        row['target_scope'] = item['target_scope']
    if kind in ('duplicate_skill', 'unused_skill', 'broken_link'):
        row['undo_action'] = 'restore'
        if 'target_scope' in row:
            row['archive'] = str(targets.archive_path(facade, name, receipt_id))
        else:
            row['archives_before'] = sorted(_archive_paths(facade, name))
    elif kind in ('unused_mcp', 'stabilize_mcp'):
        row['undo_action'] = 'enable'
    elif kind == 'defer_mcp':
        row['undo_action'] = 'restore_defer_mcp'
    elif kind == 'enable_tool_search':
        row['undo_action'] = 'restore_tool_search'
        row['before'] = item.get('current')
    elif kind == 'dedupe_instructions':
        row['undo_action'] = 'restore_instruction_file'
    elif kind == 'trim_skill_listing':
        row['undo_action'] = 'restore_skill_frontmatter'
    elif kind == 'cold_guard':
        row.update(undo_action='lane', lane_result={'before': item.get('current'), 'after': 'ask'})
    return row


def apply(facade, plan, selected_ids, token):
    """Apply an approved fresh plan, recording each result without double credit."""
    if facade._is_foreign_runtime():
        return {'ok': False, 'error': 'This runtime cannot modify these settings.'}
    if not validate_token(facade, selected_ids, token):
        return {'ok': False, 'error': 'Your setup changed since the plan was shown. Run it again.'}
    try:
        with targets.receipt_lock(facade) as held:
            if not held:
                return {'ok': False, 'error': 'Another cleanup or undo is active.'}
            return _apply_locked(facade, selected_ids, token)
    except (OSError, ValueError, TypeError, KeyError, RuntimeError):
        return {'ok': False, 'error': 'Could not verify cleanup targets or backup.'}


def _apply_locked(facade, selected_ids, token):
    fresh = _fresh(facade, selected_ids)
    by_id = {item['id']: item for item in fresh['items']}
    try:
        selected = [by_id[ident] for ident in selected_ids]
        if not hmac.compare_digest(token, plan_token(selected)):
            raise ValueError('stale')
    except (KeyError, ValueError, TypeError):
        return {'ok': False, 'error': 'Your setup changed since the plan was shown. Run it again.'}
    servers = [i for i in selected if i['kind'] in ('unused_mcp', 'stabilize_mcp', 'defer_mcp', 'enable_tool_search')]
    if servers:
        from config_mutation import _identity
        target = facade.SETTINGS_PATH.resolve(strict=True)
        if _identity(target) is None:
            raise ValueError('missing settings')
    receipt_id = uuid.uuid4().hex
    directory = facade.SNAPSHOT_DIR / 'apply-safe-backups'
    if directory.is_symlink():
        raise ValueError('linked backup directory')
    directory = directory / receipt_id
    directory.mkdir(mode=0o700, parents=True, exist_ok=False)
    backup = facade._backup_settings_file(directory)
    if not backup or backup.is_symlink() or backup.parent != directory:
        return {'ok': False, 'error': 'Settings backup failed. Nothing was changed.'}
    raw = backup.read_bytes()
    original = targets._json(raw)
    if raw != facade.SETTINGS_PATH.read_bytes():
        raise ValueError('backup mismatch')
    receipt = dict(receipt_id=receipt_id, ts=datetime.now().isoformat(), items=[],
                   backup_path=str(backup), backup_sha256=targets.digest(raw), selected_ids=selected_ids)
    if servers:
        binding = _mcp_binding(target, raw)
        if facade.SETTINGS_PATH.resolve(strict=True) != target or any(
                i.get('mcp_binding') != binding for i in servers
                if 'mcp_binding' in i or not i.get('target_scope')):
            raise ValueError('settings target changed during backup')
        receipt['mcp_binding'] = binding
    if any('target_scope' in i for i in selected):
        scope = targets.context(facade)
        if not all(all(i['target_scope'].get(k) == v for k, v in scope.items())
                   and i['target_scope']['settings_sha256'] == receipt['backup_sha256'] for i in selected):
            raise ValueError('scope changed')
        receipt['context'] = scope
    try:
        _append_receipt(facade, dict(receipt, status='pending', selected_ids=selected_ids))
    except OSError:
        return {'ok': False, 'error': 'Receipt could not be written. Nothing was changed.'}
    prior_trims = {trim['id'] for trim in structural_ledger.load_trims(facade.SNAPSHOT_DIR)}
    expected_settings = receipt['backup_sha256']
    # Archives need the initial digest. Each server move updates our expected
    # settings before the compact-window writer checks the final digest.
    order = {'duplicate_skill': 0, 'unused_skill': 0, 'trim_skill_listing': 0,
             'dedupe_instructions': 0, 'broken_link': 0,
             'unused_mcp': 1, 'stabilize_mcp': 1, 'defer_mcp': 1, 'enable_tool_search': 1}
    for item in sorted(selected, key=lambda i: order.get(i['kind'], 2)):
        ident, kind = item['id'], item['kind']
        name = ident.split(':', 1)[1] if ':' in ident else ''
        row = {'id': ident, 'kind': kind, 'ok': False}

        def record_applied():
            # Keep recovery independent of readback, trim accounting and the final item.
            row['applied'] = True
            _append_receipt(facade, {'receipt_id': receipt_id, 'status': 'applied', 'item': dict(row)})

        try:
            if kind not in ('autocompact_window', 'keepwarm_auto', 'dedupe_instructions', 'trim_skill_listing'):
                row = _intent(facade, item, receipt_id)
                if kind in ('unused_mcp', 'defer_mcp'):
                    if not row.get('target_scope'):
                        # Legacy approvals pin the entire file. Never select a
                        # different server from a fresh read after approval.
                        entry = original['mcpServers'][name]
                        row['target_scope'] = dict(path=str(target), identity=targets.server_identity(entry))
                    project = structural_ledger.encode_project(str(facade.Path.cwd()))
                    before_tok = int(item.get('eager_tokens') or item['tokens_per_request'])
                    after_tok = int(item.get('deferred_tokens') or 0) if kind == 'defer_mcp' else 0
                    scope_str = 'global' if kind == 'defer_mcp' else ('project:' + project)
                    trim = structural_ledger.make_trim('mcp_tools', name, scope_str,
                        before_tok, after_tok, structural_ledger.now_iso(), 'apply_safe', evidence=str(backup))
                    row['trim_id'] = trim['id']
                elif kind == 'enable_tool_search':
                    saved_tok = int(item.get('tokens_per_request') or 0)
                    if saved_tok > 0:
                        trim = structural_ledger.make_trim('mcp_tools', 'enable_tool_search', 'global',
                            saved_tok, 0, structural_ledger.now_iso(), 'apply_safe', evidence=str(backup))
                        row['trim_id'] = trim['id']
                _append_receipt(facade, {'receipt_id': receipt_id, 'status': 'intent', 'item': dict(row)})
            if kind in ('duplicate_skill', 'unused_skill', 'broken_link'):
                if row.get('target_scope'):
                    row['ok'] = targets.move_skill(facade, row, receipt_id)
                elif kind == 'unused_skill':
                    row['ok'] = bool(facade._manage_skill('archive', name))
            elif kind == 'stabilize_mcp':
                row['ok'] = targets.move_server(facade, name, original, row['target_scope'], 'disable',
                                                expected_settings, settings_replaced=record_applied)
                if row['ok']:
                    saved = facade.SETTINGS_PATH.read_bytes()
                    if not targets._same(targets._json(saved), original):
                        raise ValueError('Settings changed after verification')
                    expected_settings = targets.digest(saved)
                elif row.get('applied'):
                    row['error'] = 'Settings changed but verification failed. Use this receipt to undo.'
            elif kind == 'unused_mcp':
                row['ok'] = targets.move_server(facade, name, original, row['target_scope'], 'disable',
                                                expected_settings, settings_replaced=record_applied)
                if row['ok']:
                    saved = facade.SETTINGS_PATH.read_bytes()
                    if not targets._same(targets._json(saved), original):
                        raise ValueError('Settings changed after verification')
                    expected_settings = targets.digest(saved)
                    if not structural_ledger.record_trim(facade.SNAPSHOT_DIR, trim):
                        raise RuntimeError('trim not recorded')
                elif row.get('applied'):
                    row['error'] = 'Settings changed but verification failed. Use this receipt to undo.'
            elif kind == 'defer_mcp':
                result = _load_prefix_defer().apply_defer_mcp(
                    facade, name, original, row['target_scope'], expected_settings, targets,
                    settings_replaced=record_applied,
                )
                row['ok'] = bool(result.get('ok'))
                if row['ok']:
                    row['before'] = result.get('before')
                    row['after'] = result.get('after')
                    row['after_identity'] = result.get('after_identity', '')
                    saved = facade.SETTINGS_PATH.read_bytes()
                    if not targets._same(targets._json(saved), original):
                        raise ValueError('Settings changed after verification')
                    expected_settings = targets.digest(saved)
                    if not structural_ledger.record_trim(facade.SNAPSHOT_DIR, trim):
                        raise RuntimeError('trim not recorded')
                elif row.get('applied'):
                    row['error'] = 'Settings changed but verification failed. Use this receipt to undo.'
            elif kind == 'enable_tool_search':
                result = _load_prefix_defer().apply_enable_tool_search(
                    facade, item, original, row['target_scope'], expected_settings, targets,
                    settings_replaced=record_applied,
                )
                row['ok'] = bool(result.get('ok'))
                if row['ok']:
                    row['before'] = result.get('before')
                    row['after'] = result.get('after')
                    row['removed_empty_env'] = bool(result.get('removed_empty_env'))
                    saved = facade.SETTINGS_PATH.read_bytes()
                    if not targets._same(targets._json(saved), original):
                        raise ValueError('Settings changed after verification')
                    expected_settings = targets.digest(saved)
                    if row.get('trim_id') and not structural_ledger.record_trim(facade.SNAPSHOT_DIR, trim):
                        raise RuntimeError('trim not recorded')
                elif row.get('applied'):
                    row['error'] = 'Settings changed but verification failed. Use this receipt to undo.'
            elif kind in ('dedupe_instructions', 'trim_skill_listing'):
                row = _intent(facade, item, receipt_id)
                def _rec_file_intent(bak, bsha, asha, dtimes=None):
                    row.update(backup_file=bak, before_sha256=bsha, after_sha256=asha)
                    if dtimes is not None:
                        row['dir_times_ns'] = dtimes
                    _append_receipt(facade, {'receipt_id': receipt_id, 'status': 'intent', 'item': dict(row)})
                def _rec_file_applied(bak, bsha, asha, dtimes=None):
                    row.update(backup_file=bak, before_sha256=bsha, after_sha256=asha, applied=True)
                    if dtimes is not None:
                        row['dir_times_ns'] = dtimes
                    _append_receipt(facade, {'receipt_id': receipt_id, 'status': 'applied', 'item': dict(row)})
                _levers = _load_instruction_levers()
                if kind == 'dedupe_instructions':
                    result = _levers.apply_dedupe_instructions(
                        facade, item, directory, targets, on_before_replace=_rec_file_intent, on_replaced=_rec_file_applied,
                    )
                else:
                    result = _levers.apply_trim_skill_listing(
                        facade, name, item, directory, targets, on_before_replace=_rec_file_intent, on_replaced=_rec_file_applied,
                    )
                row.update(
                    ok=bool(result.get('ok')),
                    backup_file=result.get('backup_file', row.get('backup_file')),
                    before_sha256=result.get('before_sha256', row.get('before_sha256')),
                    after_sha256=result.get('after_sha256', row.get('after_sha256')),
                )
                if result.get('dir_times_ns') is not None:
                    row['dir_times_ns'] = result['dir_times_ns']
                if row['ok']:
                    saved_tok = int(item.get('tokens_per_request') or 0)
                    if saved_tok > 0:
                        if kind == 'trim_skill_listing':
                            t_comp, t_item, t_scope = 'skills', name, 'global'
                        else:
                            t_path = str((item.get('target_scope') or {}).get('path') or '')
                            t_comp, t_item = 'claude_md_dedupe', ident
                            t_scope = ('global' if t_path.startswith(str(facade.CLAUDE_DIR))
                                       else 'tree:' + structural_ledger.encode_project(str(facade.Path(t_path).parent)))
                        ftrim = structural_ledger.make_trim(
                            t_comp, t_item, t_scope, saved_tok, 0,
                            structural_ledger.now_iso(), 'apply_safe',
                            evidence=str(row.get('backup_file') or ''),
                        )
                        if structural_ledger.record_trim(facade.SNAPSHOT_DIR, ftrim):
                            row['trim_id'] = ftrim['id']
            elif kind == 'autocompact_window':
                def record_window(setting):
                    intent = {'id': ident, 'kind': kind, 'ok': False,
                              'undo_action': 'restore_window', 'setting': setting}
                    _append_receipt(facade, {'receipt_id': receipt_id, 'status': 'intent', 'item': intent})
                result = autocompact_advice.apply_item(facade, item, before_write=record_window,
                                                       expected_sha256=expected_settings)
                row.update(ok=bool(result.get('ok')), undo_action='restore_window', before=result.get('before'), after=result.get('after'), setting=result, main_model=item.get('model'), previous_window=item.get('current'), applied_at=datetime.now().isoformat())
                if row['ok']:
                    record_applied()
            elif kind in ('cold_guard', 'keepwarm_auto'):
                from importlib import import_module
                from . import config_cache
                if 'config_path' in item:
                    config_cache.check_path(facade, item['config_path'])
                    row['config_path'] = item['config_path']
                    if kind == 'cold_guard':
                        row['choice'] = item['choice']
                module = import_module('.' + kind, __package__)
                if kind == 'keepwarm_auto':
                    def record_choice(done):
                        row.update(undo_action='lane', lane_result=done)
                        _append_receipt(facade, {'receipt_id': receipt_id, 'status': 'intent', 'item': dict(row)})
                    result = module.apply_item(facade, item, record_choice, receipt_id)
                else:
                    result = module.apply_item(facade, item)
                row.update(ok=bool(result.get('ok')), undo_action='lane', before=result.get('before'), after=result.get('after'), lane_result=result)
                if kind == 'cold_guard' and row['ok']:
                    record_applied()
        except Exception as exc:
            row['ok'] = False
            row['error'] = type(exc).__name__
        if kind in ('duplicate_skill', 'unused_skill'):
            added = _archive_paths(facade, name) - set(row.get('archives_before', ()))
            source = facade.CLAUDE_DIR / 'skills' / name
            if row.get('archive'):
                added &= {row['archive']}
            if len(added) == 1 and not os.path.lexists(source):
                row.update(applied=True, archive=added.pop())
                new_trims = [trim for trim in structural_ledger.load_trims(facade.SNAPSHOT_DIR)
                             if trim['id'] not in prior_trims and trim.get('component') == 'skills' and trim.get('item') == name]
                hidden = not new_trims and structural_ledger.trim_truth.is_hidden(facade.Path(row['archive']) / 'SKILL.md')
                if len(new_trims) != 1 and not hidden:
                    row.update(ok=False, error='structural-trim-not-verified')
            elif row['ok']:
                row.update(ok=False, error='archive-not-verified')
        receipt['items'].append(row)
        try:
            _append_receipt(facade, {'receipt_id': receipt_id, 'status': 'item', 'item': row})
        except OSError:
            row['receipt_error'] = True
            break
    try:
        if len(receipt['items']) != len(selected) or any(i.get('receipt_error') for i in receipt['items']):
            raise OSError('incomplete receipt')
        receipt['settings_after_sha256'] = hashlib.sha256(facade.SETTINGS_PATH.read_bytes()).hexdigest()
        _append_receipt(facade, dict(receipt, status='complete'))
    except OSError:
        return {'ok': False, 'error': 'Changes were made but the receipt could not be completed.', 'receipt': receipt}
    return {'ok': all(row['ok'] for row in receipt['items']) and len(receipt['items']) == len(selected), 'receipt': receipt}


def _receipts(facade):
    try:
        lines = (facade.SNAPSHOT_DIR / 'apply_safe_receipts.jsonl').read_text(encoding='utf-8').splitlines()
    except OSError:
        return []
    rows = []
    for line in lines:
        try:
            row = json.loads(line)
            if isinstance(row, dict):
                rows.append(row)
        except ValueError:
            continue
    return rows


def _restore_settings_format(facade, backup, expected_path=None, binding=None):
    """Restore original bytes only when no other setting differs."""
    from config_mutation import _identity
    original = backup.read_bytes()
    if binding and binding != _mcp_binding(expected_path, original):
        return False
    original_data = targets._json(original)
    with facade._settings_lock(user_initiated=True) as acquired:
        if not acquired:
            return False
        path = facade.SETTINGS_PATH.resolve(strict=True)
        if expected_path is not None and path != expected_path:
            return False
        identity = _identity(path)
        current = path.read_bytes()
        if not targets._same(targets._json(current), original_data) or current == original:
            return True
        mode = path.stat().st_mode & 0o777
        fd, temp = tempfile.mkstemp(prefix='.apply-safe-', dir=path.parent)
        try:
            with os.fdopen(fd, 'wb') as out:
                if hasattr(os, 'fchmod'):
                    os.fchmod(out.fileno(), mode)
                out.write(original)
                out.flush()
                os.fsync(out.fileno())
            if (facade.SETTINGS_PATH.resolve(strict=True) != path or _identity(path) != identity
                    or path.read_bytes() != current):
                return False
            os.replace(temp, path)
            return path.read_bytes() == original
        finally:
            if os.path.exists(temp):
                os.unlink(temp)


def _may_undo(facade, item):
    if item['kind'] == 'keepwarm_auto' and (item.get('lane_result') or {}).get('settings'):
        from . import keepwarm_auto
        return item.get('ok') or keepwarm_auto.landed(facade, item['lane_result'])
    return item.get('ok') or item.get('applied')


def undo(facade, receipt_id):
    if facade._is_foreign_runtime():
        return {'ok': False, 'error': 'This runtime cannot modify these settings.'}
    try:
        with targets.receipt_lock(facade) as held:
            if held:
                return _undo_locked(facade, receipt_id)
            return {'ok': False, 'error': 'Another cleanup or undo is active.'}
    except (OSError, ValueError, TypeError, KeyError, RuntimeError):
        return {'ok': False, 'error': 'Could not verify the receipt or target.'}


def _undo_locked(facade, receipt_id):
    rows = _receipts(facade)
    previous_undo = [row for row in rows if row.get('undo_of') == receipt_id]
    if any(row.get('ok') for row in previous_undo):
        return {'ok': False, 'error': 'This receipt was already undone.'}
    already_restored = {item['id'] for row in previous_undo for item in row.get('items', []) if item.get('ok')}
    receipt = next((row for row in reversed(rows) if row.get('receipt_id') == receipt_id and row.get('status') == 'complete'), None)
    if not receipt:
        pending = next((row for row in reversed(rows) if row.get('receipt_id') == receipt_id and row.get('status') == 'pending'), None)
        if not pending:
            return {'ok': False, 'error': 'Receipt not found.'}
        entries = [row for row in rows if row.get('receipt_id') == receipt_id and row.get('status') in ('intent', 'applied', 'item')]
        by_id = {}
        for entry in entries:
            item = dict(entry.get('item') or {})
            if entry['status'] == 'intent':
                # Legacy intents even said ok=True. Only a matching archive or
                # keep-warm's unique choice mark can prove an interrupted move.
                item.update(ok=False, applied=False, unconfirmed=True)
                if item.get('undo_action') == 'restore' and item.get('archive'):
                    item['applied'] = os.path.lexists(item['archive'])
                elif item.get('undo_action') in ('restore_instruction_file', 'restore_skill_frontmatter'):
                    item['applied'] = _load_instruction_levers().pending_file_was_applied(item)
            if item.get('id'):
                by_id[item['id']] = item
        for item in by_id.values():
            if 'archives_before' in item:
                name = item['id'].split(':', 1)[1]
                added = _archive_paths(facade, name) - set(item.pop('archives_before'))
                if len(added) == 1:
                    item['archive'] = added.pop()
                    item['applied'] = True
                else:
                    item['ok'] = False
        receipt = dict(pending, items=list(by_id.values()))
    selected = set(receipt.get('selected_ids', []))
    recorded = {item['id'] for item in receipt['items']}
    if receipt.get('status') == 'pending' and (not recorded or not recorded <= selected):
        return {'ok': False, 'error': 'Incomplete receipt. No confirmed changes to undo yet.'}
    if receipt.get('context') and targets.context(facade) != receipt['context']:
        return {'ok': False, 'error': 'Return to the original profile and project to undo.'}
    backup = facade.Path(receipt['backup_path'])
    try:
        backup.resolve().relative_to((facade.SNAPSHOT_DIR / 'apply-safe-backups').resolve())
        raw = backup.read_bytes()
        if backup.is_symlink() or targets.digest(raw) != receipt.get('backup_sha256', targets.digest(raw)):
            raise ValueError('changed backup')
        original = targets._json(raw)
        has_servers = any(i.get('undo_action') in ('enable', 'restore_defer_mcp', 'restore_tool_search')
                          for i in receipt['items'])
        legacy_unbound = 'mcp_binding' not in receipt and not (receipt.get('context') or {}).get('settings')
        if has_servers and not legacy_unbound:
            settings = facade.SETTINGS_PATH.resolve(strict=True)
            binding = _mcp_binding(settings, raw)
            if receipt.get('mcp_binding') != binding:
                # Earlier scoped receipts stored the path and digest separately.
                if ('mcp_binding' in receipt or receipt.get('context', {}).get('settings') != str(settings)
                        or receipt.get('backup_sha256') != targets.digest(raw)):
                    raise ValueError('unverified settings target')
    except (OSError, ValueError, TypeError):
        return {'ok': False, 'error': 'Settings backup is unavailable.'}
    results = [dict(id=key, ok=False) for key in sorted(selected - recorded)]
    for item in reversed(receipt['items']):
        if item['id'] in already_restored:
            continue
        if not _may_undo(facade, item):
            if item.get('unconfirmed'):
                results.append(dict(id=item['id'], ok=False, error='Write unconfirmed. Left unchanged.'))
            continue
        ident, action = item['id'], item.get('undo_action')
        if action == 'enable' and legacy_unbound:
            results.append({'id': ident, 'ok': False,
                            'error': 'This older receipt cannot verify the MCP settings path. Review it manually.'})
            continue
        name = ident.split(':', 1)[1] if ':' in ident else ''
        ok = False
        try:
            if action == 'restore' and item.get('target_scope'):
                ok = targets.move_skill(facade, item, receipt_id, restore=True)
            elif action == 'restore':
                parent = facade.CLAUDE_DIR / '_backups'
                candidates = sorted((p / name for p in parent.iterdir() if p.is_dir() and p.name.startswith(facade.SKILL_ARCHIVE_DIR_PREFIXES) and (p / name).exists()), reverse=True)
                if candidates and str(candidates[0]) == item.get('archive'):
                    ok = bool(facade._manage_skill('restore', name))
            elif action == 'enable':
                scope, current = targets.snapshot(facade)
                old = (original.get('mcpServers') or {}).get(name)
                active = current.get('mcpServers', {})
                disabled = current.get('_disabledMcpServers', {})
                if (scope['settings'] == str(settings) and isinstance(old, dict)
                        and name not in (original.get('_disabledMcpServers') or {})):
                    if name in active:
                        ok = targets._same(active[name], old) and name not in disabled
                    elif targets._same(disabled.get(name), old):
                        target = item.get('target_scope') or dict(path=str(settings), identity=targets.server_identity(old))
                        ok = targets.move_server(facade, name, current, target, 'enable', scope['settings_sha256'],
                                                 keep_disabled_map='_disabledMcpServers' in original)
            elif action == 'restore_defer_mcp':
                ok = _load_prefix_defer().undo_defer_mcp(facade, name, original, item, str(settings), targets)
            elif action == 'restore_tool_search':
                ok = _load_prefix_defer().undo_enable_tool_search(facade, original, item, str(settings), targets)
            elif action == 'restore_instruction_file':
                ok = _load_instruction_levers().undo_dedupe_instructions(facade, item)
            elif action == 'restore_skill_frontmatter':
                ok = _load_instruction_levers().undo_trim_skill_listing(facade, item)
            elif action == 'restore_window':
                ok = autocompact_advice.undo_item(facade, item.get('setting') or {})
            elif action == 'lane':
                from importlib import import_module
                from . import config_cache
                config_cache.check_path(facade, item.get('config_path'))
                module = import_module('.' + item['kind'], __package__)
                lane = dict(item.get('lane_result') or {})
                lane.update({k: item[k] for k in ('config_path', 'choice') if k in item})
                ok = bool(module.undo_item(facade, lane))
            if ok and item.get('trim_id'):
                structural_ledger.close_trim(facade.SNAPSHOT_DIR, item['trim_id'], structural_ledger.now_iso(), 'apply-safe undo')
        except Exception:
            ok = False
        results.append({'id': ident, 'ok': ok})
    try:
        complete = bool(already_restored or results) and all(row['ok'] for row in results)
        format_ok = complete
        if complete and has_servers and not legacy_unbound:
            format_ok = _restore_settings_format(facade, backup, settings, binding)
        result = {'receipt_id': uuid.uuid4().hex, 'undo_of': receipt_id, 'ts': datetime.now().isoformat(),
                  'items': results, 'ok': all(row['ok'] for row in results) and format_ok}
        _append_receipt(facade, result)
        return result
    except (OSError, ValueError, TypeError):
        return {'ok': False, 'error': 'Undo could not be fully recorded.', 'items': results}


def duplicate_cleanup(facade, args):
    """Keep the public command on the same guarded path as apply-safe."""
    parser = argparse.ArgumentParser(prog='measure.py plugin-cleanup', allow_abbrev=False)
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--token')
    opts = parser.parse_args(args)
    if opts.dry_run and opts.token:
        parser.error('Choose a preview or an approved token.')
    return main(facade, ['--json'] + (['--yes', '--token', opts.token] if opts.token else []),
                duplicates_only=True)


def _display(plan):
    """Show identities a person can review. The token covers the full internal record."""
    items = []
    out = dict(plan, items=items)
    for row in plan['items']:
        item = dict(row)
        item.pop('mcp_binding', None)
        scope = item.pop('target_scope', {})
        if scope:
            out.setdefault('context', {k: scope[k] for k in ('runtime', 'profile', 'project', 'settings')})
            item.update({k: scope[k] for k in ('path', 'link', 'peer') if k in scope})
        items.append(item)
    return out


def main(facade, args, duplicates_only=False):
    parser = argparse.ArgumentParser(prog='measure.py apply-safe', allow_abbrev=False)
    parser.add_argument('--link')
    parser.add_argument('--json', action='store_true')
    parser.add_argument('--yes', action='store_true')
    parser.add_argument('--token')
    parser.add_argument('--only')
    parser.add_argument('--undo')
    parser.add_argument('--list', action='store_true')
    options = parser.parse_args(args)
    if (sum(bool(opt) for opt in (options.link, options.only, options.list, options.undo)) > 1
            or ((options.list or options.undo) and (options.yes or options.token))
            or options.only == '' or options.link == ''):
        parser.error('Choose exactly one target.')
    if options.list:
        print(json.dumps(_receipts(facade), indent=2))
        return 0
    if options.undo:
        result = undo(facade, options.undo)
        print(json.dumps(result, indent=2))
        return 0 if result.get('ok') else 1
    try:
        plan = link_plan(facade, options.link) if options.link else build_plan(facade)
        if duplicates_only:
            plan['items'] = [i for i in plan['items'] if i['kind'] == 'duplicate_skill']
    except Exception:
        print('Could not build a safe plan from the available history.')
        return 1
    if options.only:
        requested = options.only.split(',')
        available = {item['id'] for item in plan['items']}
        if len(requested) != len(set(requested)) or not set(requested) <= available:
            print('One or more requested items are not in the current plan.')
            return 1
        plan['items'] = [item for item in plan['items'] if item['id'] in requested]
    if options.only or duplicates_only:
        plan['total_net_usd_month'] = sum(float(item['net_usd_month']) for item in plan['items'] if item.get('net_usd_month') is not None)
        if not plan.get('preview_only'):
            plan['token'] = plan_token(plan['items'])
    if options.yes and plan.get('preview_only'):
        print(plan['advice'])
        return 1
    if options.yes and not plan['items']:
        print('No current matches. Nothing changed.')
        return 1
    if options.json and not options.yes:
        print(json.dumps(_display(plan), separators=(',', ':')))
    elif not options.yes:
        for item in plan['items']:
            value = item.get('net_usd_month')
            print('{}: {} ({})'.format(item['id'], item['label'], 'unpriced' if value is None else '${:.2f}/month'.format(value)))
            scope = item.get('target_scope')
            if scope:
                print('  {} in {}'.format(item.get('config_path') or scope.get('path', scope['settings']), scope['project']))
            if item.get('basis'):
                print('  ' + str(item['basis']))
            if plan['token'] is not None and not options.only and not item.get('default_selected', True):
                print('  Not included unless you name it: apply-safe --only ' + item['id'])
        if plan.get('advice'):
            print(plan['advice'])
        if plan['token'] is not None:
            print('Plan token: ' + plan['token'])
    named = bool(options.only) and not plan.get('preview_only')
    selected = [item['id'] for item in plan['items'] if named or item.get('default_selected', True)]
    if options.yes and not selected:
        print('Nothing here is included by default. Name an offer with --only.')
        return 1
    if not selected or (options.json and not options.yes):
        return 0
    if options.yes:
        if not options.token:
            print('--yes requires --token from the displayed plan.')
            return 2
        token = options.token
    else:
        if not sys.stdin.isatty():
            return 0
        if input('Apply these {} changes? [y/N] '.format(len(selected))).strip().lower() != 'y':
            return 0
        token = plan_token([item for item in plan['items'] if item['id'] in selected])
    result = apply(facade, plan, selected, token)
    receipt = result.get('receipt')
    if receipt:
        summary = [{k: row[k] for k in ('id', 'ok', 'applied', 'error', 'receipt_error') if k in row}
                   for row in receipt['items']]
        result['receipt'] = dict(receipt_id=receipt['receipt_id'], items=summary)
    print(json.dumps(result, separators=(',', ':')))
    return 0 if result.get('ok') else 1
