"""Read-only next steps, grounded in the user's own recent savings data."""
import importlib
import json
import math
import os
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from hook_provenance import _acquire, _exclusive
from process_identity import process_start
from spawn_utils import spawn_detached

IDS = ('apply_safe', 'cold_fresh', 'skill_list', 'writes', 'stale_reads', 'routing')
REPORT_NAME = 'next_report.json'
LOCK_NAME = 'next_refresh.lock'
WINDOWS_PID_MARKER = 'next_refresh_pid.json'
WINDOWS_HANDOFF_SECONDS = 30
PLAN_NAME = 'next_apply_plan.json'
MAX_SUMMARY_BYTES = 4 * 1024 * 1024
# A filesystem timestamp can lead the wall clock by a tick on Windows.
FILE_MTIME_SKEW_SECONDS = 1


def _now():
    return datetime.now(timezone.utc)


def _read_json(path):
    try:
        value = json.loads(path.read_text(encoding='utf-8'))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError, UnicodeError):
        return {}


def _read(path):
    return _read_json(path)


def _write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix='.' + path.name, dir=str(path.parent))
    try:
        if hasattr(os, 'fchmod'):
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(value, stream)
            stream.flush()
            try:
                os.fsync(stream.fileno())
            except OSError:
                pass
        if not hasattr(os, 'fchmod'):
            os.chmod(name, 0o600)
        os.replace(name, path)
        if os.name == 'posix':
            try:
                dfd = os.open(str(path.parent), os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
                try:
                    os.fsync(dfd)
                finally:
                    os.close(dfd)
            except OSError:
                pass
    finally:
        if os.path.exists(name):
            os.unlink(name)


def _call(module, function, *args):
    try:
        return getattr(importlib.import_module('.' + module, __package__), function)(*args)
    except Exception:
        return None


def _cached_summary(facade):
    # Only a complete 30-day summary can substitute for the report calculation.
    candidates = []
    try:
        directory = facade._status_bar_dir()
        candidates.append(Path(directory) / 'global.json')
    except Exception:
        pass
    for name in ('dashboard.json', 'dashboard_data.json', 'savings_summary.json'):
        candidates.append(Path(facade.SNAPSHOT_DIR) / name)
    fresh = []
    try:
        path = Path(facade.DASHBOARD_PATH)
        info = path.stat()
        stamp = info.st_mtime
        if (info.st_size <= MAX_SUMMARY_BYTES
                and -FILE_MTIME_SKEW_SECONDS <= time.time() - stamp < 86400):
            html = path.read_text(encoding='utf-8')
            marker = 'window.__TOKEN_DATA__ = '
            start = html.index(marker) + len(marker)
            data, _ = json.JSONDecoder().raw_decode(html[start:])
            summary = data.get('savings') if isinstance(data, dict) else None
            if isinstance(summary, dict) and summary.get('period_days') == 30:
                fresh.append((stamp, summary))
    except (AttributeError, OSError, ValueError, TypeError, UnicodeError):
        pass
    for path in candidates:
        try:
            info = path.stat()
            if info.st_size > MAX_SUMMARY_BYTES:
                continue
            data = _read(path)
            stamp = data.get('computed_at', info.st_mtime)
            skew = 0 if 'computed_at' in data else FILE_MTIME_SKEW_SECONDS
            if isinstance(stamp, str):
                stamp = datetime.fromisoformat(stamp.replace('Z', '+00:00')).timestamp()
            age = time.time() - float(stamp)
            summary = data.get('savings', data)
            if (-skew <= age < 86400 and isinstance(summary, dict)
                    and summary.get('period_days') == 30
                    and any(k in summary for k in ('output_waste', 'stale_reads_reclaimable', 'model_routing'))):
                fresh.append((float(stamp), summary))
        except (OSError, ValueError, TypeError, OverflowError):
            continue
    if fresh:
        stamp, summary = max(fresh, key=lambda item: item[0])
        return summary, datetime.fromtimestamp(stamp, timezone.utc).isoformat()
    return {}, None


def _compute_summary(facade):
    try:
        summary = facade._get_merged_savings(days=30)
        if not isinstance(summary, dict):
            return None
    except Exception:
        return None
    if 'skill_listing_budget' not in summary:
        listing = None
        try:
            from . import structural_report
            listing = structural_report.skill_listing_budget(days=30, f=facade)
        except Exception:
            pass
        if listing is not None:
            summary = dict(summary, skill_listing_budget=listing)
    return summary


def _number(value):
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (TypeError, ValueError):
        return None


_USAGE_SENSITIVE_KINDS = frozenset(('unused_skill', 'duplicate_skill', 'unused_mcp'))


def _has_usage_sensitive_items(items):
    return any(
        isinstance(i, dict) and isinstance(i.get('kind'), str) and i['kind'] in _USAGE_SENSITIVE_KINDS
        for i in (items or ())
    )


def _evidence_stamp(facade):
    try:
        from . import usage_coverage
        return usage_coverage.evidence_fingerprint(facade)
    except Exception:
        return None


def _cached_plan(path, now, facade=None):
    cached = _read(path)
    try:
        stamp = datetime.fromisoformat(cached['computed_at'])
        age = (now - stamp).total_seconds()
        # A plan without its item list is an older record: its total cannot be split by overlap.
        if 0 <= age < 3600 and isinstance(cached['plan'], dict) and isinstance(cached['plan'].get('items'), list):
            plan = cached['plan']
            if _has_usage_sensitive_items(plan.get('items')) and facade is not None:
                expected = _evidence_stamp(facade)
                if expected is not None and cached.get('evidence_stamp') != expected:
                    return None, None
            return plan, stamp.isoformat()
    except (KeyError, TypeError, ValueError):
        pass
    return None, None


def _report(summary, as_of, plan, pool):
    plan = plan if isinstance(plan, dict) else {}
    items = plan.get('items') if isinstance(plan.get('items'), list) else []
    # A malformed kind drops that item only; the rest of the plan still shows.
    items = [item for item in items if isinstance(item, dict)
             and (item.get('kind') is None or isinstance(item['kind'], str))]
    kinds = {item.get('kind') or str(item.get('id', '')).split(':')[0] for item in items}
    pool = pool if isinstance(pool, dict) else {}
    listing = summary.get('skill_listing_budget') or {}
    listing = listing if isinstance(listing, dict) else {}
    def part(key):
        value = summary.get(key)
        return value if isinstance(value, dict) else {}
    count = len(items)
    apply_label = 'Apply safe savings ({} {}, one approval)'.format(count, 'change' if count == 1 else 'changes')
    # Only actionable estimates may trigger a "ready" status notice.
    preview = plan.get('preview_only')
    if preview:
        apply_label = 'Preview potential savings'
    candidates = [
        ('apply_safe', apply_label, plan.get('total_net_usd_month'), 'upper' if preview else 'firm',
         'Based on your last 30 days, after each change’s own costs.',
         plan.get('advice') if preview else 'Run /token-optimizer:apply-safe.'),
        ('skill_list', 'Trim the skill list', listing.get('cost_usd') if listing.get('available') else None, 'firm', 'Based on skill list growth and your calls in the last 30 days.', 'Review the skill list in the dashboard and choose what to archive.'),
        ('cold_fresh', 'Start fresh on cold big sessions', pool.get('cost_saved_usd', pool.get('cost_usd')), 'upper', 'Based on cold sessions in your last 30 days.', 'Start fresh when you return after an hour: /clear, then your message'),
        ('writes', 'Use targeted edits', part('output_waste').get('cost_saved_usd'), 'upper', 'Based on full-file writes in your last 30 days.', 'Use targeted edits instead of rewriting whole files.'),
        ('stale_reads', 'Avoid stale re-reads', part('stale_reads_reclaimable').get('cost_usd'), 'upper', 'Based on stale re-reads in your last 30 days.', 'Avoid re-reading unchanged files or use .contextignore.'),
        ('routing', 'Review model routing', part('model_routing').get('potential_cost_usd'), 'upper', 'Based on your model usage in the last 30 days.', 'Open the routing section of the dashboard.'),
    ]
    overlap = []
    if kinds.intersection(('cold_guard', 'keepwarm_auto')):
        overlap.append('cold_fresh')
    if kinds.intersection(('unused_skill', 'duplicate_skill')):
        overlap.append('skill_list')
    return {'schema': 1, 'as_of': as_of, 'candidates': candidates,
            'overlap': overlap, 'has_plan_items': bool(items), 'items': items}


def _result(facade, report, show_all):
    counted = _call('counted_headline', 'build_overall', facade)
    declined = _read(Path(facade.SNAPSHOT_DIR) / 'next_declined.json')
    disabled = _call('routing_default', 'routing_disabled_at', facade) is not None
    try:
        from . import routing_default
        disabled = disabled or routing_default._env_disabled(os.environ)
    except Exception:
        pass
    actions, hidden = [], []
    for ident, label, value, bound, basis, how in report['candidates']:
        number = _number(value)
        unpriced_plan = ident == 'apply_safe' and report['has_plan_items']
        reason = ('routing-off' if ident == 'routing' and disabled else
                  'declined' if ident in declined else
                  'overlap' if ident in report['overlap'] else
                  'not-positive' if (number is None or number <= 0) and not unpriced_plan else None)
        if reason:
            hidden.append({'id': ident, 'why': reason})
        else:
            actions.append({'id': ident, 'label': label, 'net_usd_month': number if number and number > 0 else None,
                            'bound': bound, 'basis': basis, 'how': how})
    actions.sort(key=lambda action: (action['bound'] != 'firm', -(action['net_usd_month'] or 0)))
    return {'schema': 1, 'as_of': report['as_of'], 'counted': counted,
            'actions': actions if show_all else actions[:5], 'hidden': hidden}


def _build(facade, summary, as_of, show_all, plan=None):
    if plan is None:
        plan = _call('apply_safe', 'build_plan', facade)
    report = _report(summary, as_of, plan, _call('cold_guard', 'pool', facade))
    return _result(facade, report, show_all)


def build(facade, show_all=False):
    summary, cached = _cached_summary(facade)
    if not cached:
        summary = _compute_summary(facade) or {}
    result = _build(facade, summary, cached or _now().isoformat(), show_all)
    if cached:
        result['cached'] = True
    return result


def _start_refresh(facade):
    try:
        argv = [sys.executable, str(Path(facade.__file__).resolve()), 'next', '--refresh-cache']
        directory = Path(facade.SNAPSHOT_DIR)
        directory.mkdir(parents=True, exist_ok=True)
    except (AttributeError, OSError):
        return
    lock = directory / LOCK_NAME
    stdio = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if os.name == 'nt':
        # The process identity covers the handoff until the child takes the lock.
        with _exclusive(lock, timeout=0) as held:
            if held:
                marker = directory / WINDOWS_PID_MARKER
                pending = _read(marker)
                pid = pending.get('pid')
                spawned_at = _number(pending.get('spawned_at'))
                now = time.time()
                # A worker that dies before taking the lock can leave a marker behind.
                start = pending.get('start')
                in_handoff = (spawned_at is not None and 0 <= now - spawned_at < WINDOWS_HANDOFF_SECONDS
                              and pid and start and facade._pid_is_running(pid)
                              and process_start(pid) == start)
                if not in_handoff:
                    child = spawn_detached(argv, **stdio)
                    if child is not None:
                        _write(marker, {'pid': child.pid, 'start': process_start(child.pid), 'spawned_at': now})
        return
    fd = _acquire(lock, timeout=0)
    if fd is not None:
        try:
            spawn_detached(argv + [str(fd)], pass_fds=(fd,), **stdio)
        finally:
            # Closing only our copy keeps the lock held by the worker.
            os.close(fd)


def _refresh(facade):
    summary = _compute_summary(facade)
    if summary is None:
        return 1
    # An upgraded install has no stored total until a dashboard refresh, so seed it here.
    if _call('counted_headline', 'build_overall', facade) is None:
        since_install = summary.get('since_install') or _call('savings', '_savings_since_install')
        all_in = (since_install or {}).get('all_in') or {}
        if not (all_in.get('routing_pending') or all_in.get('remeasuring')):
            summary['since_install'] = since_install
            _call('counted_closes', 'on_savings_refresh', facade, summary)
    plan = _call('apply_safe', 'build_plan', facade)
    if not isinstance(plan, dict):
        return 1
    pool = _call('cold_guard', 'pool', facade)
    if not isinstance(pool, dict):
        return 1
    report = _report(summary, _now().isoformat(), plan, pool)
    stamp = _evidence_stamp(facade)
    if stamp:
        report['evidence_stamp'] = stamp
    _write(Path(facade.SNAPSHOT_DIR) / REPORT_NAME, report)
    return 0


def _refresh_worker(facade, args):
    lock = Path(facade.SNAPSHOT_DIR) / LOCK_NAME
    if len(args) == 2 and os.name != 'nt':
        import fcntl

        fd = int(args[1])
        if not os.path.samestat(os.fstat(fd), lock.stat()):
            return 1
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.set_inheritable(fd, False)
        return _refresh(facade)
    with _exclusive(lock) as held:
        if not held:
            return 0
        if os.name == 'nt':
            marker = lock.with_name(WINDOWS_PID_MARKER)
            if _read(marker).get('pid') == os.getpid():
                try:
                    marker.unlink(missing_ok=True)
                except OSError:
                    pass
        return _refresh(facade)


def _foreground_report(facade):
    """(report, complete): the stored report, or what the caches hold until it exists."""
    directory = Path(facade.SNAPSHOT_DIR)
    report = _read(directory / REPORT_NAME)
    # Reports stored before their item list was kept are rebuilt like a missing one.
    complete = (report.get('schema') == 1 and isinstance(report.get('candidates'), list)
                and isinstance(report.get('items'), list))
    if complete and _has_usage_sensitive_items(report.get('items')):
        expected = _evidence_stamp(facade)
        if not expected or report.get('evidence_stamp') != expected:
            complete = False
    if not complete:
        summary, as_of = _cached_summary(facade)
        plan, plan_as_of = _cached_plan(directory / PLAN_NAME, _now(), facade=facade)
        if plan is None:
            # Skill and cold recommendations can overlap a plan still being built.
            summary.pop('skill_listing_budget', None)
            summary.pop('cache_drop', None)
        stamps = [stamp for stamp in (as_of, plan_as_of) if stamp]
        report = _report(summary, min(stamps, default=None), plan, summary.get('cache_drop'))
    return report, complete


def _refresh_quietly(facade):
    try:
        _start_refresh(facade)
    except OSError:
        pass


def _foreground_result(facade, show_all):
    report, complete = _foreground_report(facade)
    result = _result(facade, report, show_all)
    result['preparing'] = not complete
    # Imported here: change_list reads this module's report helpers.
    changes = _call('change_list', 'build', facade, report)
    result['changes'] = changes if isinstance(changes, dict) else None
    if result['as_of']:
        result['cached'] = True
    _refresh_quietly(facade)
    return result


def main(facade, args):
    if args and args[0] == '--refresh-cache':
        return _refresh_worker(facade, args)
    if args and args[0] in ('decline', 'restore'):
        if len(args) != 2 or args[1] not in IDS:
            print('Unknown action. Run measure.py next --all.')
            return 2
        directory = Path(facade.SNAPSHOT_DIR)
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / 'next_declined.json'
        _read(path)
        with _exclusive(directory / '.next_declined.lock', timeout=5.0) as held:
            if not held:
                return 1
            declined = _read_json(path)
            if args[0] == 'decline':
                declined[args[1]] = _now().date().isoformat()
            else:
                declined.pop(args[1], None)
            _write(path, declined)
        print('{} {}.'.format('Hidden' if args[0] == 'decline' else 'Restored', args[1]))
        return 0
    if any(arg not in ('--json', '--all') for arg in args):
        print('Usage: measure.py next [--json] [--all]')
        return 2
    result = _foreground_result(facade, '--all' in args)
    if '--json' in args:
        print(json.dumps(result, indent=2))
        return 0
    display = (result.get('counted') or {}).get('display') or {}
    print(display.get('short') or ('Your saved total is being calculated.' if result['preparing'] else 'Saved since install is unavailable.'))
    if result.get('cached'):
        print('as of {}'.format(result['as_of']))
    if result['preparing']:
        print('The full list is being prepared. Run /token-optimizer:next again shortly.')
    listed = result['changes'] and result['changes']['lines']
    if not result['actions'] and not listed and not result['preparing']:
        print('Nothing to do right now. You are set.')
    elif listed:
        from . import change_list
        print('\n'.join(change_list.render(result['changes'])))
    elif result['actions']:
        print("Do next. Worth per month on your own last 30 days, after each action's own costs:")
        for n, action in enumerate(result['actions'], 1):
            value = action['net_usd_month']
            amount = (('${:,.2f}/mo' if value < 10 and value % 1 else '${:,.0f}/mo').format(value)
                      if value is not None else 'unpriced')
            print('  {}. {}    {}{}  {}'.format(n, action['label'], 'up to ' if action['bound'] == 'upper' else '', amount, action['how']))
    if any(item['id'] == 'routing' and item['why'] == 'routing-off' for item in result['hidden']):
        print('Hidden: model routing (you turned it off). Everything: measure.py next --all')
    return 0


def on_savings_refresh(facade, summary):
    if not isinstance(summary, dict) or summary.get('period_days', 30) != 30:
        return
    now = _now()
    cache_path = Path(facade.SNAPSHOT_DIR) / PLAN_NAME
    plan, _ = _cached_plan(cache_path, now)
    if plan is None:
        plan = _call('apply_safe', 'build_plan', facade)
        if isinstance(plan, dict):
            _write(cache_path, {'computed_at': now.isoformat(), 'plan': plan})
        else:
            plan = {}
    result = _build(facade, summary, now.isoformat(), True, plan=plan)
    action = next((item for item in result['actions'] if item['bound'] == 'firm' and item['net_usd_month'] is not None), None)
    directory = Path(facade.SNAPSHOT_DIR)
    directory.mkdir(parents=True, exist_ok=True)
    history_path = directory / 'next_action_history.json'
    with _exclusive(directory / '.next_action_history.lock', timeout=5.0) as held:
        if not held:
            return
        history = _read_json(history_path)
        output = {}
        if action and action['net_usd_month'] >= 5:
            ident, amount = action['id'], action['net_usd_month']
            record = history.get(ident, {})
            try:
                first = datetime.fromisoformat(record['first_seen'])
                age = (now - first).total_seconds() / 86400
                old_amount = float(record['net_usd_month'])
            except (KeyError, ValueError, TypeError):
                age, old_amount = 0, amount
                record = {'first_seen': now.isoformat(), 'net_usd_month': amount}
            if amount >= 2 * old_amount or age >= 37:
                record = {'first_seen': now.isoformat(), 'net_usd_month': amount}
                age = 0
            history[ident] = record
            if age < 7:
                short = '+${:,.0f}/mo ready: /token-optimizer:next'.format(amount)
                output = {'id': ident, 'short': short[:40], 'net_usd_month': amount,
                          'first_seen': record['first_seen'], 'computed_at': now.isoformat()}
        _write(history_path, history)
        _write(directory / 'next_action.json', output)


def status_action(facade, session_id):
    data = _read(Path(facade.SNAPSHOT_DIR) / 'next_action.json')
    if data.get('id') in IDS and isinstance(data.get('short'), str):
        return {'id': data['id'], 'short': data['short'][:40]}
    return None
