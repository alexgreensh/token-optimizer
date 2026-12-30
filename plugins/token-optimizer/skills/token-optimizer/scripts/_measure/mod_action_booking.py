"""Durable, idempotent receipts for actions taken in the Claude Code mod."""
import json
import math
import os
from pathlib import Path
import re
import stat

_ID = re.compile(r'^[A-Za-z0-9._-]{1,128}$')
_USAGE = ('input_tokens', 'output_tokens', 'cache_read_input_tokens', 'cache_creation_input_tokens')


def _append(path, row):
    from hook_state_markers import after_cut_line
    flags = os.O_APPEND | os.O_CREAT | os.O_WRONLY | getattr(os, 'O_NOFOLLOW', 0)
    fd = os.open(str(path), flags, 0o600)
    with os.fdopen(fd, 'a', encoding='utf-8') as stream:
        stream.write(after_cut_line(path) + json.dumps(row, separators=(',', ':'), allow_nan=False) + '\n')


def _identity(event):
    sid, ident = event.get('session_id'), event.get('action_id')
    if not isinstance(sid, str) or not _ID.fullmatch(sid) or not isinstance(ident, str) or not _ID.fullmatch(ident):
        raise ValueError('invalid identity')
    when = float(event['timestamp'])
    if not math.isfinite(when) or when <= 0:
        raise ValueError('invalid timestamp')
    return sid, ident, when


def _snapshot(facade, event, sid):
    path = Path(event['transcript_path'])
    size, mtime = event['byte_size'], float(event['transcript_mtime'])
    if (path.name != sid + '.jsonl' or path.is_symlink() or type(size) is not int or size <= 0 or
            not math.isfinite(mtime)):
        raise ValueError('invalid snapshot')
    current = path.stat()
    if not stat.S_ISREG(current.st_mode) or current.st_size != size or abs(current.st_mtime - mtime) > 0.001:
        raise ValueError('transcript changed')
    usage, model, last = facade._keepwarm_last_usage(path)
    if not usage or not model or not facade._is_priced_model(model):
        raise ValueError('model unpriced')
    ttl = facade._keepwarm_ttl_kind(usage)
    if ttl == 'unknown' and event.get('auto'):
        _, measured, last_model = facade._status_bar_transcript_state(path)
        if measured and last_model == model:
            ttl = measured
    return {'path': str(path), 'byte_size': size, 'mtime': mtime, 'device': current.st_dev,
            'inode': current.st_ino, 'model': model, 'ttl': ttl,
            'prefix': facade._keepwarm_prefix_proxy(usage), 'last_turn': facade._keepwarm_iso_to_epoch(last)}


def _lock(facade):
    from .keepwarm_rearm import writer_lock
    return writer_lock(facade, 2.0)


def _compatible(rows, sid):
    return all(row.get('session_id') == sid and row.get('action') == 'warm' for row in rows)


def _prepare(facade, event, sid, ident, when):
    snapshot = _snapshot(facade, event, sid)
    estimate = facade._keepwarm_ping_cost_est(snapshot['prefix'], snapshot['model'])
    if not math.isfinite(estimate) or estimate <= 0:
        raise ValueError('estimate unavailable')
    db = facade._init_trends_db()
    db.close()
    with _lock(facade) as acquired:
        if not acquired:
            return {'ok': False, 'reason': 'ledger-locked'}
        from . import keepwarm_auto, keepwarm_safety
        try:
            rows = keepwarm_auto.read_ledger(facade._keepwarm_ledger_path())
        except (ValueError, OSError) as exc:
            return {'ok': False, 'reason': keepwarm_auto.accounting_error(exc)}
        existing = [r for r in rows if r.get('action_id') == ident]
        if existing:
            return {'ok': False, 'reason': 'attempt-already-reserved' if _compatible(existing, sid) else 'identity-conflict'}
        if keepwarm_safety._pending_attempt(rows, sid, when):
            return {'ok': False, 'reason': 'attempt-in-progress'}
        flags = {key: event[key] for key in ('auto', 'proof') if key in event}
        if flags.get('auto'):
            last_turn = snapshot['last_turn']
            context = event.get('context_tokens')
            if type(context) is not int or not last_turn or not _snapshot_still_usable(snapshot):
                return {'ok': False, 'reason': 'snapshot-unavailable'}
            now = facade.time.time()
            if abs(now - when) > 15 or abs(context - snapshot['prefix']) > context * .1:
                return {'ok': False, 'reason': 'stale-decision'}
            decision = keepwarm_auto.decide(
                facade, sid, min(context, snapshot['prefix']), now - last_turn, snapshot['model'],
                3600 if snapshot['ttl'] == '1h' else 0,
                event.get('five_hour_pct'), event.get('week_pct'), now, rows=rows,
                cwd=facade._keepwarm_extract_cwd(snapshot['path']), worst_tokens=max(context, snapshot['prefix']))
            if decision['action'] != 'ping':
                return {'ok': False, 'reason': decision['reason']}
            snapshot['proof_context'] = context
            estimate = max(estimate, decision['ping_cost_usd'], decision['reserve_usd'])
            when = now
            flags['dollars'] = decision['dollars']
        _append(facade._keepwarm_ledger_path(), {'status': 'firing', 'source': 'claude-code-mod',
            'action': 'warm', 'action_id': ident, 'attempt_key': ident, 'session_id': sid,
            'ts': when, 'est_cost_usd': estimate, 'snapshot': snapshot, **flags})
        from .keepwarm_rearm import verify_spend
        verify_spend(acquired)
    return {'ok': True, 'duplicate': False}


def _cancel(facade, event, sid, ident, when):
    with _lock(facade) as acquired:
        if not acquired:
            return {'ok': False, 'reason': 'ledger-locked'}
        rows = [r for r in facade._keepwarm_load_ledger_rows() if r.get('action_id') == ident]
        if not rows or not _compatible(rows, sid) or any(r.get('status') == 'ok' for r in rows):
            return {'ok': False, 'reason': 'reservation-unavailable'}
        if not any(r.get('status') == 'cancelled' for r in rows):
            when = max([when] + [r['ts'] for r in rows if r.get('status') == 'firing'])
            _append(facade._keepwarm_ledger_path(), {'status': 'cancelled', 'source': 'claude-code-mod',
                'action': 'warm', 'action_id': ident, 'session_id': sid, 'ts': when,
                **{key: event[key] for key in ('auto', 'proof') if key in event}})
    return {'ok': True}


def _unproved(facade, sid, ident, when):
    with _lock(facade) as acquired:
        if not acquired:
            return {'ok': False, 'reason': 'ledger-locked'}
        rows = [r for r in facade._keepwarm_load_ledger_rows() if r.get('action_id') == ident]
        if not _compatible(rows, sid) or not any(r.get('status') == 'firing' and r.get('auto') is True for r in rows):
            return {'ok': False, 'reason': 'reservation-unavailable'}
        if not any(r.get('proof') is False for r in rows):
            _append(facade._keepwarm_ledger_path(), {'status': 'unproved', 'source': 'claude-code-mod',
                'action': 'warm', 'session_id': sid, 'action_id': ident, 'ts': when,
                'auto': True, 'proof': False})
    return {'ok': True}


def _snapshot_still_usable(snapshot):
    try:
        path = Path(snapshot['path'])
        current = path.stat()
        return (not path.is_symlink() and stat.S_ISREG(current.st_mode) and
                (current.st_dev, current.st_ino) == (snapshot['device'], snapshot['inode']) and
                current.st_size >= snapshot['byte_size'] and
                (current.st_size > snapshot['byte_size'] or abs(current.st_mtime - snapshot['mtime']) <= 0.001))
    except (KeyError, TypeError, OSError):
        return False


def record(facade, event):
    """Reserve then book usage once; credit only a subsequently proven warm return."""
    try:
        if isinstance(event, dict) and event.get('action') == 'fresh':
            from . import mod_fresh_booking
            return mod_fresh_booking.record(facade, event)
        if isinstance(event, dict) and event.get('action') in ('clean', 'clean-first'):
            from . import mod_compaction_booking
            return mod_compaction_booking.record(facade, event)
        if isinstance(event, dict) and event.get('action') == 'suggestions-skipped':
            from . import suggestion_savings
            return suggestion_savings.record(facade, event)
        if not isinstance(event, dict) or event.get('action') not in ('warm', 'warm-prepare', 'warm-cancel', 'warm-unproved'):
            return {'ok': False, 'reason': 'unsupported-action'}
        if any(key in event and type(event[key]) is not bool for key in ('auto', 'proof')):
            return {'ok': False, 'reason': 'invalid-auto-proof'}
        sid, ident, when = _identity(event)
        if event['action'] == 'warm-unproved':
            return _unproved(facade, sid, ident, when)
        if event['action'] == 'warm-prepare':
            return _prepare(facade, event, sid, ident, when)
        if event['action'] == 'warm-cancel':
            return _cancel(facade, event, sid, ident, when)
        usage = event['usage']
        if not isinstance(usage, dict) or any(type(usage.get(key)) is not int or usage[key] < 0 for key in _USAGE):
            return {'ok': False, 'reason': 'invalid-usage'}
        # Old callers can submit an already answered attempt; new mod calls reserve first.
        facade.SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)
        with _lock(facade) as acquired, facade._keepwarm_lock() as state:
            if not acquired or not state:
                return {'ok': False, 'reason': 'ledger-locked'}
            existing = [r for r in facade._keepwarm_load_ledger_rows() if r.get('action_id') == ident]
            if existing and not _compatible(existing, sid):
                return {'ok': False, 'reason': 'identity-conflict'}
            if any(r.get('status') == 'cancelled' for r in existing):
                return {'ok': False, 'reason': 'reservation-cancelled'}
            reservation = next((r for r in existing if r.get('status') == 'firing'), None)
            snapshot = reservation.get('snapshot') if reservation else _snapshot(facade, event, sid)
            if not isinstance(snapshot, dict):
                return {'ok': False, 'reason': 'snapshot-unavailable'}
            flags = {key: event[key] for key in ('auto', 'proof') if key in event}
            if flags.get('auto') or (reservation and reservation.get('auto') is True):
                from .keepwarm_auto import proof_ok
                if reservation is None or reservation.get('auto') is not True:
                    return {'ok': False, 'reason': 'reservation-unavailable'}
                # Clients can echo the earlier request time. An outcome must
                # settle its reservation or the spend summary charges it twice.
                when = max(when, reservation['ts'])
                flags = {'auto': True, 'proof': flags.get('proof') is True and proof_ok(
                    usage, snapshot.get('proof_context')) and not any(r.get('proof') is False for r in existing)}
            model, ttl = snapshot['model'], snapshot['ttl']
            creation = usage['cache_creation_input_tokens']
            cost = facade._get_model_cost(model, usage['input_tokens'], usage['output_tokens'],
                 usage['cache_read_input_tokens'], creation, cache_create_1h=creation,
                 cache_create_5m=0, per_request=True)
            if not math.isfinite(cost) or cost <= 0:
                return {'ok': False, 'reason': 'cost-unavailable'}
            db = facade._init_trends_db()
            db.close()
            pause_key = facade._keepwarm_pause_key(sid, when)
            arms = facade.load_keepwarm_records()
            same_pause = next((r for r in arms if r.get('session_id') == sid and
                               r.get('byte_size') == snapshot['byte_size'] and
                               r.get('transcript_mtime') == snapshot['mtime'] and r.get('pings_fired')), None)
            if same_pause is not None:
                pause_key = facade._keepwarm_pause_key(sid, same_pause['ts'])
            row = {'status': 'ok', 'source': 'claude-code-mod', 'action': 'warm', 'action_id': ident,
                   'attempt_key': ident, 'session_id': sid, 'pause_key': pause_key, 'ts': when, **flags,
                   'model': model, 'cost_usd': cost, 'cost_basis': 'conservative-1h-write' if creation else 'reported-usage', 'usage': dict(usage)}
            finished = [r for r in existing if r.get('status') == 'ok']
            if not finished:
                _append(facade._keepwarm_ledger_path(), row)
            usable = _snapshot_still_usable(snapshot)
            if event.get('answered', True) is True and usable and flags.get('proof') is not False:
                if same_pause is None and not any(r.get('manual_action_id') == ident for r in arms):
                    _append(facade._keepwarm_sidecar_path(), {'session_id': sid, 'transcript_path': snapshot['path'],
                        'transcript_mtime': snapshot['mtime'], 'byte_size': snapshot['byte_size'], 'model': model,
                        'prefix_proxy': snapshot['prefix'], 'ttl_kind': ttl, 'last_turn_ts': snapshot['last_turn'] or when,
                        'ts': when, 'state': 'armed', 'owner': None, 'pings_fired': [when],
                        'pause_key': pause_key, 'manual_action_id': ident, 'auto_warm': flags.get('auto', False)})
                elif same_pause is not None and not finished and flags.get('auto'):
                    latest = [r for r in arms if r.get('session_id') == sid and r.get('ts') == same_pause['ts']][-1]
                    _append(facade._keepwarm_sidecar_path(), dict(latest, auto_warm=True,
                            pings_fired=[*latest['pings_fired'], when]))
        return {'ok': True, 'pause_key': pause_key, 'cost_usd': cost, 'duplicate': bool(finished), 'resume_trackable': usable}
    except Exception as exc:
        return {'ok': False, 'reason': 'receipt-unavailable', 'exception_class': type(exc).__name__}


def main(facade):
    """Read a single bounded action receipt from standard input."""
    if '--selftest' in facade.args[1:]:
        from . import mod_action_selftest
        return mod_action_selftest.main(facade)
    event = None
    try:
        raw = facade.sys.stdin.read(65537)
        if len(raw) > 65536:
            raise ValueError('receipt too large')
        event = json.loads(raw)
        if isinstance(event, dict) and event.get('action') == 'diagnostic':
            from . import mod_action_diagnostics
            mod_action_diagnostics.log(facade.SNAPSHOT_DIR, {'action': 'fork', 'reason': str(event.get('reason', 'failed'))[:200]})
            result = {'ok': True}
        else:
            result = record(facade, event)
    except (ValueError, TypeError):
        result = {'ok': False, 'reason': 'invalid-receipt'}
    if not result['ok'] or result.get('reason') == 'receipt-unavailable':
        from . import mod_action_diagnostics
        mod_action_diagnostics.log(facade.SNAPSHOT_DIR, {'action': event.get('action') if isinstance(event, dict) else None, **result})
    print(json.dumps(result, separators=(',', ':')))
    return 0 if result['ok'] else 1
