import os
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'skills/token-optimizer/scripts'))
from _measure import session_effect


def test_parallel_evidence_matches_serial_for_small_transcripts(tmp_path, monkeypatch):
    from _measure import evidence_parallel, transcript_stream
    paths = []
    for number in range(260):
        path = tmp_path / ('%04d.jsonl' % number)
        path.write_text('{"type":"user","timestamp":"2026-01-01T00:00:00Z"}\n')
        paths.append(str(path))
    items = [(path, Path(path).stat()) for path in paths]
    parallel = {item[0]: result for batch in evidence_parallel.batches(items, None, transcript_stream.LARGE_BYTES)
                for item, result in batch}
    monkeypatch.setattr(session_effect, '_PARALLEL_EVIDENCE_MIN', 10000)
    with sqlite3.connect(':memory:') as conn:
        serial = session_effect._evidence(conn, paths, None)
    assert parallel == serial


def test_pool_failure_falls_back_without_losing_evidence(tmp_path, monkeypatch):
    from _measure import evidence_parallel
    path = tmp_path / 'session.jsonl'
    path.write_text('{"type":"user","timestamp":"2026-01-01T00:00:00Z"}\n')
    item = (str(path), path.stat())
    def unavailable(*args, **kwargs):
        raise OSError('process creation unavailable')
    monkeypatch.setattr(evidence_parallel, 'ProcessPoolExecutor', unavailable)
    batches = list(evidence_parallel.batches([item], None, transcript_stream_limit()))
    assert batches[0][0][0][0] == str(path)
    assert batches[0][0][1] == session_effect.scan_transcript(str(path))


def transcript_stream_limit():
    from _measure import transcript_stream
    return transcript_stream.LARGE_BYTES


def test_pool_is_limited_to_the_guarded_cli(monkeypatch):
    from _measure import evidence_parallel
    main = sys.modules['__main__']
    monkeypatch.setattr(main, '__file__', '/unrelated/measure.py', raising=False)
    assert not evidence_parallel.safe_entrypoint()
    actual = Path(evidence_parallel.__file__).resolve().parents[1] / 'measure.py'
    monkeypatch.setattr(main, '__file__', str(actual), raising=False)
    assert evidence_parallel.safe_entrypoint()


def test_parallel_first_calls_match_serial(tmp_path):
    from _measure import evidence_parallel, first_call_context, transcript_stream
    paths = []
    for number in range(30):
        path = tmp_path / ('first-%04d.jsonl' % number)
        path.write_text('{"type":"assistant","timestamp":"2026-01-01T00:00:00Z","message":{"usage":{"input_tokens":30}}}\n')
        paths.append(path)
    items = [(str(path), path.stat()) for path in paths]
    got = [value for batch in evidence_parallel.batches(items, None, transcript_stream.LARGE_BYTES,
                                                        evidence_parallel.first_call) for _, value in batch]
    expected = [(first_call_context.observe(first_call_context.transcript(path), lambda value: round(len(value) / 4)), False)
                for path in paths]
    assert got == expected


def test_mixed_batch_preserves_large_and_small_results(tmp_path):
    from _measure import evidence_parallel
    small, large = tmp_path / 'small.jsonl', tmp_path / 'large.jsonl'
    small.write_text('{"type":"user"}\n')
    large.write_text('{"type":"user","text":"' + 'x' * 200 + '"}\n')
    items = [(str(path), path.stat()) for path in (small, large)]
    result = [value for batch in evidence_parallel.batches(items, None, 100) for _, value in batch]
    assert result == [session_effect.scan_transcript(str(path)) for path in (small, large)]



# Windows layouts driven through the pure helper: os.name is never patched, so
# pathlib keeps working on the host OS (ntpath handles the Windows strings).
def _twin(executable, windows=True, in_venv=False, present=('C:\\Python314\\pythonw.exe',)):
    from _measure import evidence_parallel
    seen = set(item.lower() for item in present)
    return evidence_parallel.gui_twin(executable, windows, in_venv, lambda path: path.lower() in seen)


def test_windows_workers_use_pythonw_so_no_console_opens():
    assert _twin('C:\\Python314\\python.exe') == 'C:\\Python314\\pythonw.exe'
    assert _twin(b'C:\\Python314\\PYTHON.EXE') == 'C:\\Python314\\pythonw.exe'
    assert _twin('C:/Python314/python.exe', present=('C:/Python314\\pythonw.exe',)) == 'C:/Python314\\pythonw.exe'


def test_worker_executable_unchanged_off_windows_and_where_pythonw_is_unsafe():
    assert _twin('C:\\Python314\\python.exe', windows=False) is None
    assert _twin('C:\\Python314\\python.exe', in_venv=True) is None
    assert _twin('C:\\Python314\\python.exe', present=()) is None
    assert _twin('C:\\Python314\\pythonw.exe') is None
    store = 'C:\\Users\\me\\AppData\\Local\\Microsoft\\WindowsApps\\python.exe'
    assert _twin(store, present=(store[:-len('python.exe')] + 'pythonw.exe',)) is None
    assert _twin('') is None and _twin(None) is None


def test_spawn_context_leaves_global_executable_alone(monkeypatch):
    import multiprocessing
    from multiprocessing import spawn
    from _measure import evidence_parallel
    before = spawn.get_executable()
    monkeypatch.setattr(evidence_parallel, 'gui_twin', lambda *args: None)
    assert evidence_parallel._spawn_context() is multiprocessing.get_context('spawn')
    monkeypatch.setattr(evidence_parallel, 'gui_twin', lambda *args: 'C:\\Python314\\pythonw.exe')
    ctx = evidence_parallel._spawn_context()
    assert ctx.get_start_method() == 'spawn' and ctx.scoped_executable == 'C:\\Python314\\pythonw.exe'
    assert spawn.get_executable() == before


def _record_launches(monkeypatch, seen, pause=0.0):
    """Stop each real launch at process creation and note what it would start."""
    import time
    from multiprocessing import spawn, util
    def launch(executable, args, passfds):
        seen.append((os.fsdecode(executable), os.fsdecode(args[0]), spawn.get_executable()))
        time.sleep(pause)
        raise OSError('CreateProcess failed')
    monkeypatch.setattr(util, 'spawnv_passfds', launch)



@pytest.mark.skipif(os.name == 'nt', reason='drives the POSIX launch; Windows re-binds __init__ the same way')
def test_scoped_start_never_changes_the_process_wide_executable(monkeypatch):
    from multiprocessing import spawn
    from _measure import evidence_parallel
    before = spawn.get_executable()
    seen = []
    _record_launches(monkeypatch, seen)
    process = evidence_parallel._ScopedSpawnContext('/opt/gui/pythonw').Process(target=print)
    with pytest.raises(OSError):
        process.start()
    # The worker gets its own interpreter while another pool's spawn would still see the old one.
    assert seen == [('/opt/gui/pythonw', '/opt/gui/pythonw', before)]
    assert spawn.get_executable() == before


@pytest.mark.skipif(os.name == 'nt', reason='drives the POSIX launch')
def test_concurrent_pools_each_see_only_their_own_executable(monkeypatch):
    import threading
    from multiprocessing import spawn
    from _measure import evidence_parallel
    before = spawn.get_executable()
    seen = []
    _record_launches(monkeypatch, seen, pause=0.002)
    contexts = [evidence_parallel._ScopedSpawnContext('/opt/gui%d/pythonw' % number) for number in range(4)]
    def start_many(ctx):
        for _ in range(10):
            with pytest.raises(OSError):
                ctx.Process(target=print).start()
    threads = [threading.Thread(target=start_many, args=(ctx,)) for ctx in contexts]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(seen) == 40
    assert all(exe == cmd and exe.startswith('/opt/gui') and active == before for exe, cmd, active in seen)
    assert spawn.get_executable() == before


def test_no_override_takes_the_standard_spawn_path(monkeypatch):
    import multiprocessing.context
    import types
    from multiprocessing import spawn
    from _measure import evidence_parallel
    before = spawn.get_executable()
    seen = []
    def start(process_obj):
        seen.append(spawn.get_executable())
        return types.SimpleNamespace(sentinel=None, poll=lambda: 0)
    monkeypatch.setattr(multiprocessing.context.SpawnProcess, '_Popen', staticmethod(start))
    monkeypatch.setattr(sys, 'frozen', True, raising=False)
    assert evidence_parallel._scoped_popen('/opt/gui/pythonw') is None
    evidence_parallel._ScopedSpawnContext('/opt/gui/pythonw').Process(target=print).start()
    assert seen == [before] and spawn.get_executable() == before


def test_scoped_pool_really_starts_workers_with_the_chosen_interpreter(tmp_path):
    import os
    import sys
    from concurrent.futures import ProcessPoolExecutor
    from multiprocessing import spawn
    from _measure import evidence_parallel
    if os.name == 'nt':
        import pytest
        pytest.skip('wrapper-script interpreter stand-in is POSIX only')
    # A framework Python reports its real path even when launched through a symlink,
    # so the stand-in records its own start instead of relying on sys.executable.
    twin, started = tmp_path / 'pythonw', tmp_path / 'started'
    twin.write_text('#!/bin/sh\necho x >> "%s"\nexec "%s" "$@"\n' % (started, sys.executable))
    twin.chmod(0o755)
    before = spawn.get_executable()
    with ProcessPoolExecutor(max_workers=1, mp_context=evidence_parallel._ScopedSpawnContext(str(twin)),
                             initializer=evidence_parallel.watch_parent) as pool:
        assert pool.submit(eval, '1 + 1').result(timeout=60) == 2
    assert started.read_text().split()
    assert spawn.get_executable() == before
