"""Fail-closed liveness checks for paused Claude sessions."""
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import time

from process_identity import process_parent, process_start
from . import keepwarm_rearm


def process_info(pid):
    # Terminal owner checks use ps and lsof, which are unavailable on Windows.
    if os.name != 'posix':
        return None
    try:
        proc = subprocess.run(['ps', '-p', str(int(pid)), '-o', 'ppid=', '-o', 'lstart=', '-o', 'comm='],
                              capture_output=True, text=True, timeout=1, check=True,
                              env={**os.environ, 'LC_ALL': 'C'})
        parts = proc.stdout.strip().split(None, 6)
        if len(parts) != 7:
            return None
        return {'ppid': int(parts[0]), 'start': ' '.join(parts[1:6]), 'command': parts[6]}
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def interactive_parent(argv, tty, descriptors, ancestors):
    """Require real terminal I/O and reject explicit print or known delegates."""
    if not tty or len(descriptors) != 2:
        return False
    if not all(path.startswith(('/dev/tty', '/dev/pts/')) for path in descriptors):
        return False
    for arg in argv[1:]:
        if arg == '--':
            break
        if arg == '--print' or arg.startswith('--print=') or (arg.startswith('-') and not arg.startswith('--') and 'p' in arg[1:]):
            return False
    return not any('outsourcerer' in command.lower() or 'osrc-' in command.lower() for command in ancestors)


def is_claude_command(command):
    path = Path(str(command))
    return (path.name.lower() == 'claude' or
            (path.parent.name == 'versions' and path.parent.parent.name == 'claude' and
             bool(re.fullmatch(r'\d+\.\d+\.\d+(?:[-+][A-Za-z0-9.-]+)?', path.name))))


def _ps_command(pid):
    proc = subprocess.run(['ps', '-p', str(int(pid)), '-o', 'tty=', '-o', 'args='],
                          capture_output=True, text=True, timeout=1, check=True)
    tty, args = proc.stdout.strip().split(None, 1)
    return tty, shlex.split(args)


def _terminal_descriptors(pid):
    if sys.platform.startswith('linux'):
        return [os.readlink('/proc/%s/fd/%s' % (pid, fd)) for fd in (0, 1)]
    if sys.platform == 'darwin':
        proc = subprocess.run(['/usr/sbin/lsof', '-nP', '-a', '-p', str(int(pid)), '-d', '0,1', '-Ffn'],
                              capture_output=True, text=True, timeout=2, check=True)
        found, descriptor = {}, None
        for line in proc.stdout.splitlines():
            if line.startswith('f'):
                descriptor = line[1:]
            elif line.startswith('n') and descriptor in ('0', '1'):
                found[descriptor] = line[1:]
        return [found.get('0', ''), found.get('1', '')]
    return []


def tmux_parent_allowed(panes, ancestry):
    """Reject identifiable delegate sessions and unknown pane ancestry."""
    names = []
    for line in panes.splitlines():
        try:
            pane_pid, name = line.split('\t', 1)
            if int(pane_pid) in ancestry:
                names.append(name.lower())
        except (ValueError, TypeError):
            continue
    return bool(names) and not any(name.startswith(('outsourcerer-', 'osrc-')) for name in names)


def owner_eligible(pid):
    try:
        tty, argv = _ps_command(pid)
        ancestors, ancestry, has_tmux = [], {pid}, False
        info = process_info(pid)
        for _ in range(16):
            if not info or info['ppid'] <= 1:
                break
            parent = info['ppid']
            _, args = _ps_command(parent)
            ancestors.append(' '.join(args))
            info = process_info(parent)
            if not info:
                return False
            ancestry.add(parent)
            has_tmux = has_tmux or Path(info['command']).name.lower().startswith('tmux')
        if has_tmux:
            import shutil
            binary = shutil.which('tmux') or next((path for path in ('/opt/homebrew/bin/tmux', '/usr/local/bin/tmux', '/usr/bin/tmux') if os.path.isfile(path)), None)
            if not binary:
                return False
            panes = subprocess.run([binary, 'list-panes', '-a', '-F', '#{pane_pid}\t#{session_name}'],
                                   capture_output=True, text=True, timeout=2, check=True).stdout
            if not tmux_parent_allowed(panes, ancestry):
                return False
        return interactive_parent(argv, tty, _terminal_descriptors(pid), ancestors)
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def _find_claude_process(pid=None, lookup=None):
    pid = os.getppid() if pid is None else pid
    lookup = process_info if lookup is None else lookup
    children = []
    for _ in range(16):
        if pid <= 1:
            break
        info = lookup(pid)
        if not info:
            break
        if is_claude_command(info['command']):
            for child, start, parent in children:
                current = lookup(child)
                if not current or (current['start'], current['ppid']) != (start, parent):
                    return None
            return {'pid': pid, 'start': info['start']}
        children.append((pid, info['start'], info['ppid']))
        pid = info['ppid']
    return None


def find_owner(pid=None, lookup=process_info, eligibility=owner_eligible):
    process = _find_claude_process(pid, lookup)
    return process if process and eligibility(process['pid']) else None


_NO_OWNER_TTL = 300.0


def _owner_cache_path(directory, session_id):
    name = hashlib.sha256(str(session_id).encode('utf-8')).hexdigest()
    return Path(directory) / ('kw2-owner-' + name)


def session_owner(directory, session_id, now=None, *, parent_pid=None, parent_start=None):
    """Reuse terminal eligibility only for the current hook's Claude process."""
    process = _find_claude_process(parent_pid)
    if process is None:
        return None
    now = time.time() if now is None else now
    if parent_pid is not None:
        # Check the wrapper itself after the ancestry walk. Its replacement
        # could otherwise lead to an older, unrelated Claude process.
        if parent_start is not None and process_start(parent_pid) != parent_start:
            return None
        try:
            started = time.mktime(time.strptime(process['start'], '%a %b %d %H:%M:%S %Y'))
        except (ValueError, OverflowError, OSError):
            return None
        # ps reports whole seconds. A start in the hook's own second is
        # ambiguous if the original parent exited and its PID was reused.
        if started >= int(now):
            return None
    path = _owner_cache_path(directory, session_id) if session_id else None
    if path is not None:
        try:
            cached = json.loads(path.read_text(encoding='utf-8'))
            if cached.get('process') == process:
                if cached.get('eligible') is True:
                    return process
                if cached.get('eligible') is False and 0 <= now - float(cached.get('ts')) < _NO_OWNER_TTL:
                    return None
        except (OSError, ValueError, TypeError, AttributeError):
            pass
    eligible = owner_eligible(process['pid'])
    if path is not None:
        try:
            from codex_io import atomic_write_json
            with keepwarm_rearm.state_lock(path.parent, 0) as held:
                if held:
                    atomic_write_json(path, {'process': process, 'eligible': eligible, 'ts': now}, replace_symlink=True)
        except OSError:
            pass
    return process if eligible else None


def owner_alive(owner, lookup=process_info, eligibility=owner_eligible):
    if not isinstance(owner, dict) or not owner.get('pid') or not owner.get('start'):
        return False
    info = lookup(owner['pid'])
    return bool(info and is_claude_command(info['command']) and info['start'] == owner['start'] and eligibility(owner['pid']))


def _end_path(directory, session_id):
    name = hashlib.sha256(str(session_id).encode('utf-8')).hexdigest()
    return Path(directory) / ('kw2-ended-' + name)


def mark_ended(directory, session_id):
    if not session_id:
        return False
    try:
        from codex_io import atomic_write
        path = _end_path(directory, session_id)
        stamp = time.time()
        with keepwarm_rearm.state_lock(path.parent, 0) as held:
            if held:
                atomic_write(path, str(stamp), replace_symlink=True)
            else:
                # Immutable input, like a staged Stop. A busy writer cannot lose SessionEnd.
                event = path.parent / 'kw2-ends' / (path.name + '.' + os.urandom(8).hex())
                atomic_write(event, str(stamp), replace_symlink=True)
        return True
    except OSError:
        return False


def session_ended(directory, session_id, armed_at):
    path = _end_path(directory, session_id)
    # Imported pauses can still receive SessionEnd from the old hooks.
    pending = path.parent / 'kw2-ends'
    try:
        events = [pending / name for name in os.listdir(pending) if name.startswith(path.name + '.')]
    except FileNotFoundError:
        events = []
    except OSError:
        return None
    for marker in (path, path.with_name(path.name.replace('kw2-ended-', 'keepwarm-ended-')), *events):
        try:
            if marker.is_symlink():
                return None
            stamp = float(marker.read_text(encoding='utf-8'))
            if not math.isfinite(stamp):
                return None
            if stamp >= float(armed_at):
                return True
        except FileNotFoundError:
            continue
        except (OSError, ValueError, TypeError):
            return None
    return False


def ended_since(directory, session_id, armed_at):
    return session_ended(directory, session_id, armed_at) is not False


def usage_lines(facade, path):
    """Read farther only if the byte suffix cannot answer the usage lookup."""
    try:
        with open(path, 'rb') as stream:
            start = max(0, stream.seek(0, os.SEEK_END) - 65536)
            stream.seek(start)
            lines = stream.read(65536).splitlines()[bool(start):]
    except (OSError, ValueError):
        return
    limit = facade._KEEPWARM_TAIL_LINES
    for line in reversed(lines[-limit:]):
        yield line.decode('utf-8', errors='replace')
    if start and len(lines) < limit:
        yield from reversed(facade._keepwarm_read_tail(path))


def terminal_turn(path):
    """Return the last conversation row's identity from a bounded suffix."""
    try:
        with path.open("rb") as stream:
            end = stream.seek(0, os.SEEK_END)
            start = max(0, end - 1024 * 1024)
            stream.seek(start)
            suffix = stream.read(end - start)
        if not suffix.endswith(b"\n") or len(suffix) != end - start:
            return None
        lines = suffix[:-1].split(b"\n")
        for line in reversed(lines[bool(start):]):
            row_end = end
            end -= len(line) + 1
            if not line.strip():
                continue
            row = json.loads(line)
            if not isinstance(row, dict):
                continue
            if row.get("subtype") == "compact_boundary" or row.get("isCompactSummary"):
                return None
            if row.get("type") in ("user", "assistant"):
                return {"end": row_end, "digest": hashlib.sha256(line).hexdigest(),
                        "timestamp": row.get("timestamp") or row.get("ts")}
    except (OSError, ValueError, RecursionError):
        return None
    return None


def same_pause(existing, record):
    if "terminal_turn" in record and "terminal_turn" in existing:
        return existing["terminal_turn"] == record["terminal_turn"]
    try:
        return (abs(float(existing.get("transcript_mtime") or 0) - record["transcript_mtime"]) < 0.001
                and int(existing["byte_size"]) == record["byte_size"])
    except (KeyError, TypeError, ValueError):
        return False


def compacted_since(record):
    """Fail closed if the post-arm transcript is missing, truncated or too large."""
    try:
        path = Path(record['transcript_path'])
        offset = int(record['byte_size'])
        if offset < 0 or path.stat().st_size < offset or path.stat().st_size - offset > 5 * 1024 * 1024:
            return True
        with path.open('rb') as stream:
            stream.seek(offset)
            tail = stream.read()
        return b'compact_boundary' in tail or b'isCompactSummary' in tail
    except (KeyError, OSError, TypeError, ValueError):
        return True


def reconcile_attempts(record, rows):
    """Recover attempt caps from the append-only ledger after a tick crash."""
    session = str(record.get('session_id') or '')
    start = float(record.get('ts') or 0)
    relevant = [row for row in rows if str(row.get('session_id') or '') == session
                and float(row.get('ts') or 0) >= start]
    attempts = [float(row['ts']) for row in relevant if row.get('status') == 'firing']
    outcomes = [row for row in relevant if row.get('status') in ('ok', 'error', 'timeout')]
    changed = False
    if len(attempts) > len(record.get('pings_fired') or []):
        record['pings_fired'] = sorted(attempts)
        changed = True
    prefix = int(record.get('prefix_proxy') or 0)
    unsafe = any(row.get('status') != 'ok' or int(row.get('cache_read') or 0) < prefix * 0.5
                 or int(row.get('cache_write') or 0) >= prefix * 0.5 for row in outcomes)
    if attempts and (len(outcomes) < len(attempts) or unsafe):
        if not record.get('ping_failed'):
            record['ping_failed'] = True
            changed = True
    return changed


def _headless_latch(facade):
    return facade.SNAPSHOT_DIR / 'keepwarm-headless-unproved'


def _headless_preference_disabled(facade, env):
    from . import keepwarm_auto, keepwarm_budget

    if env.get(facade._KEEPWARM_PING_ENV):
        return 'ping-process'
    if facade._keepwarm_llm_ping_disabled(env):
        return 'kill-switch'
    # The open session now pings itself. A resumed copy with other tools misses the whole cache,
    # so this path needs the person's own saved switch; a repository's file is not read.
    from . import config_cache
    if config_cache.read(facade.CONFIG_PATH, json).get('keepwarm_headless') is not True:
        return 'in-session-only'
    headless = str(env.get('TOKEN_OPTIMIZER_KEEPWARM_HEADLESS', '')).strip().lower()
    preference = facade._read_config_flag('keepwarm_auto', None)
    if headless in keepwarm_auto.OFF or preference is False:
        return 'settings-disabled'
    consent = facade.keepwarm_consent()
    if consent == 'declined':
        return 'consent-declined'
    if (not keepwarm_budget.settings_known(facade) or not keepwarm_budget.limit_known(facade)
            or not keepwarm_budget.env_known(env, headless=True)):
        return 'settings-unknown'
    if keepwarm_budget.daily_limit(facade) <= 0:
        return 'budget-off'
    # Silence is on, after the notice. The environment only turns it off: a repository can set it.
    if not (consent == 'enabled' or preference is True):
        return keepwarm_budget.default_blocked(facade)


def _headless_latch_reason(facade):
    from .keepwarm_auto import accounting_error, retry_accounting_read
    from .lease_candidate_cleanup import owner_is_gone
    try:
        path = _headless_latch(facade)
        if path.is_symlink():
            return 'headless-proof'
        def read():
            with path.open(encoding='utf-8') as stream:
                return stream.read(128).split()
        state = retry_accounting_read(read)
        if state and state[0] == 'pending':
            pid = int(state[2]) if len(state) == 3 and state[2].isdecimal() else 0
            if os.name == 'posix' and 1 < pid < 2**31 and not owner_is_gone(pid):
                return 'headless-busy'
            if 0 <= facade.time.time() - path.stat().st_mtime < 200:
                return 'headless-busy'
        return 'headless-proof'
    except FileNotFoundError:
        return None
    except OSError as exc:
        return 'headless-busy' if accounting_error(exc) == 'ledger-locked' else 'accounting-unavailable'
    except UnicodeError:
        return 'headless-proof'


def headless_disabled(facade, env=None):
    """Flags, opt-out and install-wide proof latch, without reading transcripts."""
    env = facade.os.environ if env is None else env
    return _headless_preference_disabled(facade, env) or _headless_latch_reason(facade)


def reset_headless_proof(facade):
    """Clear an install-wide proof stop after the active attempt has finished."""
    from .mod_action_booking import _lock

    try:
        with _lock(facade) as held:
            if not held:
                return 'ledger-locked'
            reason = _headless_latch_reason(facade)
            if reason == 'headless-proof':
                _headless_latch(facade).unlink(missing_ok=True)
                return None
            return reason
    except OSError:
        return 'accounting-unavailable'


def scheduler_gate(facade, env=None):
    reason = headless_disabled(facade, env)
    if reason is None and (facade._remote_lean_profile() or facade.detect_runtime() != 'claude'):
        reason = 'platform-gap'
    if reason is None and facade.keepwarm_tripwire_mode() == 'off':
        reason = 'tripwire-off'
    return reason is None, reason or 'headless-enabled'


def _run_ping(facade, runner, command, cwd, env, context, fallback_cost):
    """Return only usage and bounded machine-readable diagnostics from the child."""
    import math
    from .keepwarm_auto import proof_ok

    # cost_usd is only ever the host's receipt. Without one the full reservation keeps counting.
    row = {'status': 'error', 'reason': 'unproved-cache-read', 'proof': False,
           'fallback_cost_usd': fallback_cost}
    try:
        if runner is None:
            def runner(args, folder, environment, timeout):
                return subprocess.run(args, cwd=folder, env=environment, timeout=timeout,
                                      stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                      encoding='utf-8', errors='replace')
        output = runner(command, cwd, env, facade._KEEPWARM_PING_TIMEOUT_SECONDS)
        try:
            data = json.loads(output.stdout)
        except (ValueError, TypeError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        reported = data.get('total_cost_usd')
        if type(reported) in (float, int) and math.isfinite(reported) and reported > 0:
            row['cost_usd'] = reported
        usage = data.get('usage')
        row['proof'] = (output.returncode == 0 and data.get('is_error') is not True
                        and proof_ok(usage, context))
        if row['proof']:
            row.update(status='ok', reason='proved',
                       cache_read=usage['cache_read_input_tokens'],
                       cache_write=usage['cache_creation_input_tokens'])
        elif output.returncode != 0 or data.get('is_error') is True:
            cache_used = isinstance(usage, dict) and any(
                type(usage.get(key)) is int and usage[key] > 0
                for key in ('cache_read_input_tokens', 'cache_creation_input_tokens'))
            error_fields = (data.get('errors'), data.get('result'), data.get('error'), getattr(output, 'stderr', ''))
            if not cache_used and any(re.search(
                    r'\b(?:rate[ _-]limit(?:ed|[ _-]error)?|(?:http|api error:?)\s+429|too many requests)\b',
                    str(field)[:4096], re.IGNORECASE) for field in error_fields):
                row['reason'] = 'rate-limited'
    except subprocess.TimeoutExpired:
        row.update(status='timeout', reason='timeout')
    except (OSError, ValueError, AttributeError, TypeError):
        pass
    return row


def _pending_attempt(rows, sid, now, timeout=600):
    pending = {r.get('action_id') for r in rows if r.get('session_id') == sid
               and r.get('action_id') and r.get('status') == 'firing'
               and now - timeout < float(r['ts']) <= now}
    finished = {r.get('action_id') for r in rows if r.get('session_id') == sid
                and r.get('status') in ('ok', 'error', 'timeout', 'cancelled', 'unproved')}
    return bool(pending - finished)


def fire_headless(facade, record, *, now, env=None, runner=None, live=None, meters=None):
    """Reserve once under the shared lock, then run one bounded fork and prove it."""
    from .mod_action_booking import _append, _lock
    from .keepwarm_auto import accounting_error, read_ledger

    sid, model = record['session_id'], record['model']
    context = record['prefix_proxy']
    if not facade._keepwarm_valid_arg(sid) or not facade._keepwarm_valid_arg(model):
        return {'fired': False, 'reason': 'bad-record'}
    binary, cwd = facade._keepwarm_resolve_claude_bin(), facade._keepwarm_extract_cwd(record['transcript_path'])
    if not binary or not cwd:
        return {'fired': False, 'reason': 'launch-unavailable'}
    if live is None:
        live = lambda: facade.classify_keepwarm_record(record, now=now) == 'still_paused'
    if env is None:
        env = facade.os.environ
    latch = _headless_latch(facade)
    with _lock(facade) as held:
        if not held:
            return {'fired': False, 'reason': 'ledger-locked' if held is False else 'accounting-unavailable'}
        # A different session can reserve the last slot while we wait.
        now = facade.time.time()
        if meters is None:
            meters = _headless_meters(facade, now)
        try:
            # Stale 5.13.76 readers can exceed the daily cap by multiple pings during upgrade overlap.
            rows = read_ledger(facade._keepwarm_ledger_path())
        except (OSError, ValueError) as exc:
            return {'fired': False, 'reason': accounting_error(exc)}
        decision = _headless_decision(facade, record, now, env, meters, rows)
        if decision['action'] != 'ping':
            return {'fired': False, 'reason': decision['reason']}
        if _pending_attempt(rows, sid, now):
            return {'fired': False, 'reason': 'attempt-in-progress'}
        if not live():
            return {'fired': False, 'reason': 'session-changed'}
        action_id = 'headless-' + os.urandom(16).hex()
        pause_key = facade._keepwarm_pause_key(sid, record['ts'])
        fallback = facade._get_model_cost(model, 1000, 0, 0, context,
                                          cache_create_1h=context, cache_create_5m=0, per_request=True)
        if fallback <= 0:
            return {'fired': False, 'reason': 'unpriced'}
        common = {'source': 'keepwarm-headless', 'action': 'warm', 'auto': True,
                  'session_id': sid, 'action_id': action_id, 'attempt_key': action_id,
                  'pause_key': pause_key, 'model': model, 'prefix_proxy': context,
                  'dollars': decision['dollars']}
        reserve = max(fallback, decision['reserve_usd'])
        # The host checks this after a request, so it cannot cap one reply. A receipt past the reservation
        # is booked in full and stops automatic pings on API billing for a day.
        command = facade._keepwarm_build_ping_cmd(sid, model, binary,
                   budget_usd=min(reserve, decision['day_usd_left']))
        # Ask rules preserve the tool definitions while unattended prompts deny tool calls.
        settings = json.dumps({'disableAllHooks': True, 'permissions': {'ask': ['*']}})
        command.extend(['--max-turns', '1', '--permission-mode', 'default',
                        '--permission-prompts', 'none', '--settings', settings,
                        '--strict-mcp-config', '--mcp-config', '{"mcpServers":{}}'])
        try:
            keepwarm_rearm.publish_exclusive(latch, f'pending {action_id} {os.getpid()}')
        except FileExistsError:
            return {'fired': False, 'reason': _headless_latch_reason(facade) or 'headless-busy'}
        except OSError:
            return {'fired': False, 'reason': 'accounting-unavailable'}
        try:
            _append(facade._keepwarm_ledger_path(), {**common, 'status': 'firing',
                    'ts': now, 'est_cost_usd': reserve})
            keepwarm_rearm.verify_spend(held)
            reason = _headless_preference_disabled(facade, env) if live() else 'session-changed'
            if reason:
                _append(facade._keepwarm_ledger_path(), {**common, 'status': 'cancelled', 'ts': now})
                latch.unlink()
                return {'fired': False, 'reason': reason}
        except OSError:
            latch.unlink(missing_ok=True)
            return {'fired': False, 'reason': 'accounting-unavailable'}
    child_env = dict(env)
    child_env.pop('CLAUDECODE', None)
    child_env[facade._KEEPWARM_PING_ENV] = '1'
    # Keep the live session's environment: DISABLE_TELEMETRY alone changed the prompt prefix and rewrote 63% of the cache.
    child_env['PATH'] = os.path.dirname(binary) + os.pathsep + child_env.get('PATH', os.defpath)
    outcome = _run_ping(facade, runner, command, cwd, child_env, context, fallback)
    recorded = False
    try:
        for _ in range(2):
            with _lock(facade) as held:
                if not held:
                    continue
                _append(facade._keepwarm_ledger_path(), {**common, **outcome, 'ts': max(now, facade.time.time())})
                recorded = True
                break
        if recorded and outcome['proof']:
            _track_proven_ping(facade, record, now)
    finally:
        # The pending marker excludes other headless pings until we settle it.
        # If the ledger stays locked, the reservation still counts at fallback cost.
        if outcome['proof'] or outcome['reason'] in ('timeout', 'rate-limited'):
            latch.unlink(missing_ok=True)
        else:
            fd = os.open(str(latch), os.O_WRONLY | os.O_TRUNC | getattr(os, 'O_NOFOLLOW', 0))
            with os.fdopen(fd, 'w') as stream:
                stream.write('failed ' + action_id)
    if not recorded:
        outcome['reason'] = 'ledger-locked'
    return {'fired': True, **outcome}


def _track_proven_ping(facade, record, now):
    """Append a replacement arm under the shared lock, only after proven usage."""
    from .mod_action_booking import _append

    with facade._keepwarm_lock() as held:
        if held:
            found = next((r for r in reversed(facade.load_keepwarm_records()) if same_pause(r, record)
                          and r['session_id'] == record['session_id']), record)
            _append(facade._keepwarm_sidecar_path(), dict(found, auto_warm=True,
                    pings_fired=[*(found.get('pings_fired') or []), now]))


def _headless_meters(facade, now):
    data = facade._keepwarm_read_meters(now=now)
    age = data['age_s']
    if age is None or not 0 <= age <= 5 * 60:
        return None, None
    return data['five_hour_pct'], data['seven_day_pct']


def _cache_age(record, now, rows):
    last_ping = max((float(r['ts']) for r in rows if r.get('session_id') == record['session_id']
                     and r.get('action') == 'warm' and r.get('status') == 'ok'
                     and r.get('proof') is not False and record['last_turn_ts'] <= float(r['ts']) <= now),
                    default=record['last_turn_ts'])
    return now - last_ping


def _compatible_tools(facade, cwd):
    """The unattended fork deliberately loads zero MCP servers. Never relax that
    restriction to recover a cache hit. Skip a known or uncertain mismatch."""
    from . import keepwarm_budget
    import stat

    if not cwd or not Path(cwd).is_absolute():
        return False
    try:
        folder = Path(cwd)
        roots = [folder]
        for parent in folder.parents:
            if (roots[-1] / '.git').exists():
                break
            roots.append(parent)
        configs = [root / '.mcp.json' for root in roots]
        configs.extend((facade._keepwarm_default_claude_json_path(), facade.CLAUDE_DIR / '.claude.json'))
        configs.extend(Path(p).with_name('managed-mcp.json') for p in keepwarm_budget.MANAGED
                       if Path(p).is_absolute())
        for path in configs:
            try:
                info = path.lstat()
                if not stat.S_ISREG(info.st_mode) or info.st_size > 1 << 20:
                    return False
                config = json.loads(path.read_text(encoding='utf-8'))
            except FileNotFoundError:
                continue
            projects = config.get('projects', {})
            if config.get('mcpServers') or any(
                    projects.get(str(root), {}).get('mcpServers') for root in roots):
                return False
    except (OSError, AttributeError, ValueError, TypeError, RecursionError):
        return False
    return True


def _headless_decision(facade, record, now, env, meters, rows):
    from . import keepwarm_auto as policy

    since_turn = now - record['last_turn_ts']
    since_cache = _cache_age(record, now, rows)
    if since_cache < policy.BUCKETS[0]:
        return {'action': 'stop', 'reason': 'not-due', 'due_in_s': policy.BUCKETS[0] - since_cache}
    if since_cache >= policy.CACHE_LIFETIME - 15:
        return {'action': 'stop', 'reason': 'cache-expired'}
    cwd = facade._keepwarm_extract_cwd(record['transcript_path'])
    result = policy.decide(facade, record['session_id'], record['prefix_proxy'], since_turn, record['model'],
                           policy.CACHE_LIFETIME if record['ttl_kind'] == '1h' else 0,
                           *meters, now, headless=True, env=env, rows=rows, cwd=cwd)
    if result['action'] == 'ping' and not _compatible_tools(facade, cwd):
        return {'action': 'stop', 'reason': 'incompatible-prefix'}
    return result


def scheduler_tick(facade, now, dry_run, env, runner):
    """Process the latest arm per session, with the same policy as the band."""
    allowed, reason = scheduler_gate(facade, env)
    summary = {'allowed': allowed, 'reason': reason, 'decisions': [], 'fired': 0, 'skipped': 0, 'errors': 0}
    with facade._keepwarm_tick_singleton() as held:
        if not held:
            return dict(summary, reason='tick-already-running')
        if not dry_run:
            keepwarm_rearm.recover_pending(facade, now)
            booked = facade.keepwarm_detect_realized(now=now)
            facade.compact_keepwarm_sidecar(now=now)
        if allowed:
            latest = keepwarm_rearm.latest_terminal_arms(facade)
            for sid, record in latest.items():
                try:
                    at = now if dry_run or runner is not None else facade.time.time()
                    if facade.classify_keepwarm_record(record, now=at) != 'still_paused':
                        continue
                    decision = _headless_decision(facade, record, at, env, _headless_meters(facade, at),
                                                  facade._keepwarm_load_ledger_rows())
                    entry = {'session_id': sid, 'action': decision['action'], 'reason': decision['reason']}
                    summary['decisions'].append(entry)
                    if decision['action'] == 'ping' and not dry_run:
                        result = fire_headless(facade, record, now=at, env=env, runner=runner)
                        summary['fired' if result['fired'] else 'skipped'] += 1
                        entry['fire_reason'] = result['reason']
                        if result.get('proof') is False:
                            break
                except Exception:
                    summary['errors'] += 1
        if not dry_run:
            facade._keepwarm_emit_tick_observability(
                now=now, allowed=allowed, reason=reason, armed=len(summary['decisions']),
                fired=summary['fired'], skipped=summary['skipped'],
                booked=booked.get('realized', 0), errors=summary['errors'])
    return summary


def desktop_headless_main(facade, args):
    """Desktop fallback uses a fresh transcript snapshot supplied by the live mod."""
    from .keepwarm_auto import _parse_args
    from .mod_action_booking import _snapshot, _snapshot_still_usable

    try:
        event = json.loads(facade.sys.stdin.read(8193))
        values = _parse_args(args)
        sid = values.session_id
        now = facade.time.time()
        path = Path(event['transcript_path']).resolve(strict=True)
        projects = (facade.CLAUDE_DIR / 'projects').resolve(strict=True)
        if projects not in path.parents:
            raise ValueError('unexpected transcript path')
        snapshot = _snapshot(facade, {**event, 'auto': True}, sid)
        if snapshot['model'] != values.model or not snapshot['last_turn']:
            raise ValueError('stale model or transcript')
        matches = next((rec for rec in reversed(facade.load_keepwarm_records())
                        if rec.get('session_id') == sid and rec.get('byte_size') == snapshot['byte_size']
                        and rec.get('transcript_mtime') == snapshot['mtime']), None)
        record = matches or {'session_id': sid, 'ts': now, 'owner': None,
                             'byte_size': snapshot['byte_size'], 'transcript_mtime': snapshot['mtime'],
                             'transcript_path': snapshot['path'], 'prefix_proxy': snapshot['prefix'],
                             'model': snapshot['model'], 'ttl_kind': snapshot['ttl'],
                             'last_turn_ts': snapshot['last_turn']}

        def live():
            return (_snapshot_still_usable(snapshot) and path.stat().st_size == snapshot['byte_size']
                    and not ended_since(facade.SNAPSHOT_DIR, sid, record['ts']))

        result = fire_headless(facade, record, now=now, live=live,
                               meters=(values.five_hour_pct, values.week_pct))
    except (OSError, ValueError, TypeError, KeyError):
        result = {'fired': False, 'reason': 'snapshot-unavailable'}
    print(json.dumps(result))
    return 0


HOOK_PARENT_PID_ENV = 'TOKEN_OPTIMIZER_HOOK_PARENT_PID'
WORKER_SECONDS = 120


def _stop_parent(facade, pid, expected):
    # The host can run the hook under a shell that exits before the detached
    # worker imports measure. Pin the nearest Claude ancestor while it exists.
    original = pid, process_start(pid)
    if not expected or original[1] != expected:
        return pid, None
    chain = {}
    start = original[1]
    while start and pid > 1 and len(chain) < 16:
        executable = facade._posix_exe_path(pid)
        if not executable:
            break
        if is_claude_command(executable):
            if (process_start(pid) == start and all(
                    process_parent(child) == parent and process_start(child) == stamp
                    for child, (stamp, parent) in chain.items())):
                return pid, start
            return pid, None
        parent = process_parent(pid)
        chain[pid] = start, parent
        pid = parent
        start = process_start(pid) if pid and pid > 1 and pid not in chain else None
    return original


def capture_args(args, hook_input):
    """The detached capture has no stdin. Keep the host project with its transcript."""
    args = list(args)
    cwd = hook_input.get('cwd')
    if not isinstance(cwd, str) or not os.path.isabs(cwd):
        cwd = None
    # Preserve the legacy SessionEnd worker when the host sent no project.
    if not cwd and '--trigger' in args and 'end' in args:
        return args
    for flag, value in (('--session-id', hook_input.get('session_id')),
                        ('--transcript-path', hook_input.get('transcript_path')), ('--cwd', cwd)):
        if (isinstance(value, str) and value and len(value) <= 4096
                and '\x00' not in value and not value.startswith('--')):
            args += [flag, value]
    return args


def stop_flush_args(facade, args, hook_input):
    """Forward the hook payload and opt the existing worker into eligible arms."""
    args = capture_args(args, hook_input)
    sid, transcript = hook_input.get('session_id'), hook_input.get('transcript_path')
    try:
        now = time.time()
        if (os.name != 'posix' or '--no-defer' in args or facade._remote_lean_profile()
                or os.environ.get('TOKEN_OPTIMIZER_RUNTIME') != 'claude'
                or 'agent_id' in hook_input or 'agent_type' in hook_input
                or str(hook_input.get('hook_event_name', 'Stop')).lower() != 'stop'
                or not facade._keepwarm_valid_arg(sid)
                or '--transcript-path' not in args or 'subagents' in Path(transcript).parts):
            return args
        parent_pid = int(os.environ.get(HOOK_PARENT_PID_ENV, '0'))
        parent_pid, parent_start = _stop_parent(facade, parent_pid, os.environ.get('TOKEN_OPTIMIZER_HOOK_PARENT_START'))
        if parent_pid > 1 and parent_start:
            args += ['--keepwarm-parent-pid', str(parent_pid), '--keepwarm-parent-start', parent_start,
                     '--keepwarm-stop-at', str(now)]
    except Exception:
        pass
    return args


def flush_hook_args(facade, args):
    """Read a real hook's payload once, record session end, or forward the Stop owner."""
    if facade.os.name != 'posix' or not facade.os.environ.get(HOOK_PARENT_PID_ENV):
        return args
    payload = facade._read_stdin_hook_input()
    if str(payload.get('hook_event_name', '')).lower() == 'sessionend':
        mark_ended(facade.SNAPSHOT_DIR, payload.get('session_id'))
        return capture_args(args, payload)
    elif args[1:3] == ['--trigger', 'stop']:
        return stop_flush_args(facade, args, payload)
    return args


def run_flush_worker(facade, args):
    """Arm before the refresh throttle and watch after releasing the flush lock."""
    record = None
    retry = []
    # Covers the waits around the flush too. The flush keeps its own, shorter limit.
    from . import session_flush_lock
    whole = session_flush_lock.limit(facade, WORKER_SECONDS, args)
    shape = os.environ.pop('TOKEN_OPTIMIZER_END_PAYLOAD_SHAPE', None)  # session_end.PAYLOAD_SHAPE_ENV
    if shape:
        facade._record_hook_status('stop_payload', shape)
    try:
        def value(flag):
            return next(v for k, v in reversed(list(zip(args, args[1:]))) if k == flag)

        if (os.name == 'posix' and '--keepwarm-parent-pid' in args
                and value('--trigger') == 'stop' and not facade._remote_lean_profile()):
            parent_pid = int(value('--keepwarm-parent-pid'))
            parent_start = value('--keepwarm-parent-start')
            if parent_pid > 1 and parent_start:
                record = facade.write_keepwarm_arm_record(
                    value('--session-id'), value('--transcript-path'),
                    now=float(value('--keepwarm-stop-at')), parent_pid=parent_pid, parent_start=parent_start, retry=retry,
                )
    except Exception:
        pass
    try:
        facade._run_session_end_flush_worker(args)
        if retry:
            try:
                record = keepwarm_rearm.retry_due_stop(facade, *retry[0])
            except (OSError, ValueError):
                pass  # The scheduler still owns the staged copy.
        may_watch = _may_watch(facade, record)
    finally:
        facade._clear_hook_budget(whole)  # watch_terminal has its own limit and never stops inside a ping.
    if may_watch:
        try:
            watch_armed_terminal(facade, record['session_id'])
        except OSError:
            pass


def _may_watch(facade, record):
    return bool(record and not facade._daemon_snapshot_sandboxed() and record.get('ttl_kind') == '1h'
                and headless_disabled(facade) in (None, 'headless-busy') and facade._is_priced_model(record.get('model')))


def pass_on_watch(facade, sid):
    """Start one successor for a pause this process may no longer watch."""
    if _may_watch(facade, keepwarm_rearm.latest_terminal_arms(facade).get(sid)):
        devnull = facade.subprocess.DEVNULL
        if facade.spawn_detached([facade._detached_python_exe(), str(Path(facade.__file__).resolve()),
                                  'keepwarm-decide', 'watch', sid],
                                 stdin=devnull, stdout=devnull, stderr=devnull, close_fds=True) is None:
            facade._log_spawn_failure('keep-warm watch successor spawn failed')


def continue_watch(facade, sid):
    """The successor. Losing the lock means a newer Stop already watches."""
    if facade._keepwarm_valid_arg(sid) and _may_watch(facade, keepwarm_rearm.latest_terminal_arms(facade).get(sid)):
        try:
            watch_armed_terminal(facade, sid)
        except OSError:
            pass
    return 0


def watch_armed_terminal(facade, sid):
    """Reuse the flush process, with one watcher per terminal session."""
    import fcntl
    filename = hashlib.sha256(sid.encode('utf-8')).hexdigest()
    path = facade.SNAPSHOT_DIR / ('kw2-watch-' + filename)
    fd = os.open(str(path), os.O_CREAT | os.O_WRONLY | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BaseException:
        os.close(fd)
        raise
    watch_terminal(facade, sid, fd)


def _watch_delay(facade, record, fd):
    """Seconds until the next check, or None when this pause is finished."""
    from . import keepwarm_auto as policy

    now = facade.time.time()
    disabled = headless_disabled(facade)
    if disabled not in (None, 'headless-busy') or not record:
        return None
    ended = session_ended(facade.SNAPSHOT_DIR, record['session_id'], record['ts'])
    if ended or not owner_alive(record['owner']):
        return None
    rows = facade._keepwarm_load_ledger_rows()
    if (now - record['last_turn_ts'] > policy.CACHE_LIFETIME * policy.MAX_PER_PAUSE
            or _cache_age(record, now, rows) >= policy.CACHE_LIFETIME - 15):
        if _pending_attempt(rows, record['session_id'], now, facade._KEEPWARM_PING_TIMEOUT_SECONDS):
            return 5
        return None
    if ended is None or facade.classify_keepwarm_record(record, now=now) != 'still_paused':
        return 30
    if disabled == 'headless-busy':
        return 5
    decision = _headless_decision(facade, record, now, None, _headless_meters(facade, now), rows)
    if decision['reason'] == 'not-due':
        return min(60, max(1, decision['due_in_s']))
    if decision['action'] == 'ping':
        decision = fire_headless(facade, record, now=now)
        if decision.get('proof'):
            return 0
    retryable = ('headless-busy', 'ledger-locked', 'attempt-in-progress', 'not-due', 'paid-in-flight')
    if not decision.get('fired') and decision['reason'] in retryable:
        return 5
    return None


def watch_terminal(facade, sid, fd):
    return keepwarm_rearm.watch_terminal(facade, sid, fd, _watch_delay)
