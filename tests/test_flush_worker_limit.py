"""An end-of-session worker always ends, says where it stopped, and loses nothing."""
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from test_keepwarm_arm_dedup import m  # noqa: F401 (fixture)
from test_keepwarm_rearm import stops  # noqa: F401 (fixture)
from _measure import keepwarm_auto as policy
from _measure import keepwarm_safety as safety

SCRIPTS = Path(__file__).resolve().parents[1] / 'skills/token-optimizer/scripts'
LIMIT = policy.CACHE_LIFETIME
pytestmark = pytest.mark.skipif(os.name != 'posix', reason='terminal watchers use flock')


def busy_session(stops, monkeypatch, state='still_paused', answers=lambda: True):
    """The person answers within seconds, for hours. Every answer renews the pause."""
    clock, spawned = [time.time()], []
    record = {'session_id': stops.sid, 'owner': {'pid': 1}, 'ts': clock[0], 'last_turn_ts': clock[0],
              'ttl_kind': '1h', 'model': 'claude-sonnet-5', 'terminal_turn': {'end': clock[0]}}

    def sleep(seconds):
        clock[0] += seconds
        if answers():
            record.update(ts=clock[0], last_turn_ts=clock[0], terminal_turn={'end': clock[0]})
        assert clock[0] - started < 10 * LIMIT, 'the watcher never ends'

    started = clock[0]
    monkeypatch.setattr(stops.mod, 'time', SimpleNamespace(time=lambda: clock[0], sleep=sleep))
    monkeypatch.setattr(stops.mod, 'load_keepwarm_records', lambda *a, **kw: [dict(record)])
    monkeypatch.setattr(stops.mod, 'classify_keepwarm_record', lambda *a, **kw: state)
    monkeypatch.setattr(stops.mod, '_keepwarm_load_ledger_rows', lambda: [])
    monkeypatch.setattr(stops.mod, 'spawn_detached', lambda cmd, **kw: spawned.append(cmd) or True)
    monkeypatch.setattr(safety, 'headless_disabled', lambda *a: None)
    monkeypatch.setattr(safety, 'owner_alive', lambda owner: True)
    monkeypatch.setattr(safety, '_headless_meters', lambda *a: (None, None))
    monkeypatch.setattr(safety, '_headless_decision',
                        lambda *a: {'action': 'stop', 'reason': 'not-due', 'due_in_s': 60})
    return SimpleNamespace(age=lambda: clock[0] - started, spawned=spawned, record=record, clock=clock)


def test_watcher_has_a_total_limit_and_hands_an_open_pause_on(stops, monkeypatch):
    session = busy_session(stops, monkeypatch)
    safety.watch_armed_terminal(stops.mod, stops.sid)
    assert LIMIT <= session.age() <= LIMIT + 60
    (command,) = session.spawned
    assert command[2:] == ['keepwarm-decide', 'watch', stops.sid]
    status = json.loads(stops.mod.HOOK_STATUS_FILE.read_text())
    assert status['keepwarm_watch']['result'].startswith('reached its')


def test_watcher_at_its_limit_leaves_a_working_session_to_the_next_stop(stops, monkeypatch):
    session = busy_session(stops, monkeypatch, state='resumed')
    safety.watch_armed_terminal(stops.mod, stops.sid)
    assert LIMIT <= session.age() <= LIMIT + 60
    assert session.spawned == []


def test_successor_takes_over_only_when_nobody_watches(stops, monkeypatch):
    import fcntl
    busy_session(stops, monkeypatch)
    watched = []
    monkeypatch.setattr(safety, '_may_watch', lambda *a: True)
    monkeypatch.setattr(safety, 'watch_terminal', lambda f, sid, fd: (watched.append(sid), os.close(fd)))
    assert policy.main(stops.mod, ['watch', stops.sid]) == 0
    assert watched == [stops.sid]
    path, = stops.mod.SNAPSHOT_DIR.glob('kw2-watch-*')
    with path.open('a') as holder:
        fcntl.flock(holder, fcntl.LOCK_EX)
        assert policy.main(stops.mod, ['watch', stops.sid]) == 0
    assert watched == [stops.sid]


WORKER = '''import sys, time
sys.path.insert(0, {scripts!r})
import measure
from _measure import cli, keepwarm_safety, lifecycle, session_flush_lock
real = measure._run_session_end_flush_worker
measure._run_session_end_flush_worker = lambda args, budget_seconds={budget}: real(args, budget_seconds)
{patch}
sys.argv[0] = 'measure.py'
cli.main()
'''


@pytest.fixture
def home(tmp_path):
    """A made-up home. Nothing here can reach the real one."""
    root = tmp_path / 'home'
    projects = root / '.claude/projects/-made-up'
    projects.mkdir(parents=True)
    stamp = time.strftime('%Y-%m-%dT%H:%M:%S.000Z', time.gmtime(time.time() - 600))
    for n in range(3):
        sid = f'{n}0000000-0000-4000-8000-000000000000'
        rows = []
        for turn in range(4):
            rows.append({'type': 'user', 'sessionId': sid, 'timestamp': stamp,
                         'message': {'role': 'user', 'content': 'made up'}})
            rows.append({'type': 'assistant', 'sessionId': sid, 'timestamp': stamp, 'requestId': f'r{n}{turn}',
                         'message': {'id': f'm{n}{turn}', 'role': 'assistant', 'model': 'claude-sonnet-5',
                                     'content': [{'type': 'text', 'text': 'made up'}],
                                     'usage': {'input_tokens': 10, 'output_tokens': 20}}})
        (projects / f'{sid}.jsonl').write_text(''.join(json.dumps(r) + '\n' for r in rows))
    env = {k: v for k, v in os.environ.items() if not k.startswith(('CLAUDE', 'TOKEN_OPTIMIZER', 'CODEX'))}
    env.update(HOME=str(root), TOKEN_OPTIMIZER_RUNTIME='claude', CLAUDE_CONFIG_DIR=str(root / '.claude'),
               CLAUDE_PLUGIN_DATA=str(root / 'plugin-data'), PYTHONDONTWRITEBYTECODE='1')

    def start(name, budget, patch='', *args):
        script = tmp_path / f'{name}.py'
        script.write_text(WORKER.format(scripts=str(SCRIPTS), budget=budget, patch=patch))
        return subprocess.Popen([sys.executable, str(script), 'session-end-flush-worker', '--trigger', 'end', '--quiet', *args],
                                env=env, cwd=str(root), stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)

    def find(name):
        return next(iter(root.rglob(name)), None)

    def status():
        path = next(p for p in root.rglob('*.json') if 'stop_flush' in p.read_text(errors='replace'))
        return json.loads(path.read_text())['stop_flush']['result']

    return SimpleNamespace(root=root, start=start, find=find, status=status)


def counted(home):
    with sqlite3.connect(home.find('trends.db')) as conn:
        return sorted(r[0].rsplit('/', 1)[-1] for r in conn.execute('SELECT jsonl_path FROM session_log'))


def test_stuck_step_ends_is_named_and_the_next_run_counts_everything_once(home):
    stuck = home.start('stuck', 6, 'def collect_sessions(**kw):\n    time.sleep(600)\n'
                                   'measure.collect_sessions = collect_sessions')
    stuck.communicate(timeout=120)
    assert 'collect_sessions' in home.status() and home.status().startswith('timed out')
    assert len(home.status()) < 200 and '\n' not in home.status()
    # The refresh pause is two minutes. Let the next run be due.
    marker = home.find('.last-session-end-refresh')
    os.utime(marker, (time.time() - 600,) * 2)
    for name in ('second', 'third'):
        run = home.start(name, 90, 'measure.generate_standalone_dashboard = lambda **kw: None')
        _, err = run.communicate(timeout=180)
        assert run.returncode == 0, err
        assert len(counted(home)) == 3 and len(set(counted(home))) == 3
        os.utime(marker, (time.time() - 600,) * 2)


def test_five_sessions_ending_behind_a_held_database_all_end(home):
    run = home.start('seed', 90, 'measure.generate_standalone_dashboard = lambda **kw: None')
    _, err = run.communicate(timeout=180)
    assert run.returncode == 0, err
    os.utime(home.find('.last-session-end-refresh'), (time.time() - 600,) * 2)
    before = counted(home)
    holder = sqlite3.connect(home.find('trends.db'), isolation_level=None)
    holder.execute('BEGIN IMMEDIATE')
    try:
        patch = 'measure.generate_standalone_dashboard = lambda **kw: None'
        workers = [home.start(f'end{n}', 15, patch, '--session-id', f'{n % 3}0000000-0000-4000-8000-000000000000')
                   for n in range(5)]
        for worker in workers:
            worker.communicate(timeout=150)
    finally:
        holder.execute('ROLLBACK')
        holder.close()
    assert counted(home) == before


def test_flush_that_hits_its_limit_still_starts_the_keepwarm_watch(stops, monkeypatch):
    from _measure import session_flush_lock
    spawned = []
    monkeypatch.setattr(stops.mod, 'spawn_detached', lambda cmd, **kw: spawned.append(cmd[2:]) or True)
    monkeypatch.setattr(safety, '_may_watch', lambda *a: True)
    armed = {'session_id': stops.sid, 'owner': {'pid': 1}, 'ts': time.time()}
    monkeypatch.setattr(stops.mod, 'load_keepwarm_records', lambda *a, **kw: [armed])
    args = ['session-end-flush-worker', '--trigger', 'stop', '--session-id', stops.sid]
    for extra, expected in ((['--keepwarm-parent-pid', '7'], [['keepwarm-decide', 'watch', stops.sid]]), ([], [])):
        del spawned[:]
        limit = session_flush_lock.limit(stops.mod, 60, args + extra)
        limit._run_on_timeout()  # what the watchdog runs just before it ends the process
        limit.cancel()
        assert spawned == expected


def test_stop_that_meets_the_lock_at_the_limit_is_passed_on(stops, monkeypatch):
    session = busy_session(stops, monkeypatch, state='resumed')
    close = os.close

    def newer_stop(fd):
        # It armed, met the lock and left just before the watcher let go.
        monkeypatch.setattr(stops.mod, 'classify_keepwarm_record', lambda *a, **kw: 'still_paused')
        close(fd)

    monkeypatch.setattr(os, 'close', newer_stop)
    safety.watch_armed_terminal(stops.mod, stops.sid)
    monkeypatch.setattr(os, 'close', close)
    assert len(session.spawned) == 1


def test_a_failing_flush_disarms_the_outer_limit(stops, monkeypatch):
    from _measure import session_flush_lock
    limits, real = [], session_flush_lock.limit
    monkeypatch.setattr(session_flush_lock, 'limit', lambda *a: limits.append(real(*a)) or limits[-1])

    def broken(args):
        raise RuntimeError('made up')

    monkeypatch.setattr(stops.mod, '_run_session_end_flush_worker', broken)
    with pytest.raises(RuntimeError):
        safety.run_flush_worker(stops.mod, ['session-end-flush-worker', '--trigger', 'stop'])
    assert len(limits) == 1 and limits[0]._cancelled.is_set()


def test_limit_never_cuts_off_a_due_ping_and_the_watcher_ends_after_it(stops, monkeypatch):
    """The last answer comes just before the limit. The ping is due 55 minutes later."""
    session = busy_session(stops, monkeypatch, answers=lambda: session.age() < LIMIT - 120)
    due, pings, rows = policy.BUCKETS[0], [], []

    def decide(facade, record, now, *args):
        wait = (pings[-1] if pings else record['last_turn_ts']) + due - now
        return {'action': 'stop', 'reason': 'not-due', 'due_in_s': wait} if wait > 0 else {'action': 'ping', 'reason': 'due'}

    def fire(facade, record, now):
        pings.append(now)
        return {'fired': True, 'proof': True, 'reason': 'ok'}

    monkeypatch.setattr(safety, '_headless_decision', decide)
    monkeypatch.setattr(safety, 'fire_headless', fire)
    monkeypatch.setattr(safety, '_cache_age', lambda record, now, rows: now - (pings[-1] if pings else record['last_turn_ts']))
    safety.watch_armed_terminal(stops.mod, stops.sid)
    assert pings and 0 <= pings[0] - session.record['last_turn_ts'] - due <= 1
    assert session.spawned == []
    pause = session.clock[0] - session.record['last_turn_ts']
    assert pause <= policy.CACHE_LIFETIME * policy.MAX_PER_PAUSE + 60


def test_unfinished_dashboard_is_handed_over_before_the_report(stops, monkeypatch):
    from _measure import session_flush_lock
    order = []
    monkeypatch.setattr(stops.mod, '_record_hook_status', lambda *a: order.append('report'))
    limit = session_flush_lock.limit(stops.mod, 60, [])
    limit.add_on_timeout(lambda: order.append('dashboard'))
    limit._run_on_timeout()
    limit.cancel()
    assert order == ['dashboard', 'report']
