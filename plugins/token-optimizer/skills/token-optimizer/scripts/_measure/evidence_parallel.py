"""Bounded parallel transcript scanning without sharing database handles."""
import os
import time
import multiprocessing
import multiprocessing.context
import ntpath
import sys
import threading
from concurrent.futures import ProcessPoolExecutor
from multiprocessing import spawn
from pathlib import Path

_POOL_GATE = threading.BoundedSemaphore(1)
_EXECUTABLE_LOCK = threading.Lock()


def safe_entrypoint():
    """Only spawn from the guarded CLI, never an arbitrary embedding script."""
    main = getattr(sys.modules.get('__main__'), '__file__', '')
    try:
        return bool(main) and Path(main).resolve() == (Path(__file__).resolve().parents[1] / 'measure.py').resolve()
    except (OSError, ValueError):
        return False


def watch_parent():
    """A killed regeneration must not strand idle scanner processes."""
    parent = multiprocessing.parent_process()
    if parent is None:
        return
    def stop_with_parent():
        parent.join()
        os._exit(1)
    threading.Thread(target=stop_with_parent, daemon=True).start()


def gui_twin(executable, windows, in_venv, is_file):
    """Return the pythonw.exe to start Windows workers with, or None.

    Pure on purpose: it takes the platform facts as arguments and uses ntpath,
    so tests can drive Windows layouts on any OS without patching os.name.

    The dashboard regeneration runs without a console, so every python.exe
    worker would get a new visible one. pythonw.exe sits next to python.exe in
    python.org, winget, install-manager and conda layouts. Store installs
    (WindowsApps) are left alone, like python-launcher.sh does, and so are
    venvs: the base pythonw.exe would start without the venv, and the venv's
    own pythonw.exe is a redirector that multiprocessing cannot hand pipes to.
    When no usable twin exists nothing changes, and a broken one only breaks
    the pool, which batches() already falls back from to serial scanning.
    """
    if not windows or in_venv or not executable:
        return None
    exe = os.fsdecode(executable)
    if ntpath.basename(exe).lower() == 'pythonw.exe' or 'windowsapps' in exe.lower():
        return None
    gui = ntpath.join(ntpath.dirname(exe), 'pythonw.exe')
    return gui if is_file(gui) else None


class _ScopedExecutableProcess(multiprocessing.context.SpawnProcess):
    """A spawn process that uses its own interpreter only while it starts.

    multiprocessing keeps the spawn interpreter in one module global, and
    context.set_executable() rewrites it for every later spawn in the process.
    Here it is swapped in under a lock just for this start and restored in a
    finally, so other pools and later spawns keep the interpreter they had,
    even when the start raises or several of our pools start at once.
    Module level so the child can unpickle it.
    """
    _scoped_executable = None

    @staticmethod
    def _Popen(process_obj):
        start = multiprocessing.context.SpawnProcess._Popen
        executable = process_obj._scoped_executable
        if executable is None:
            return start(process_obj)
        with _EXECUTABLE_LOCK:
            previous = spawn.get_executable()
            spawn.set_executable(executable)
            try:
                return start(process_obj)
            finally:
                spawn.set_executable(previous)


class _ScopedSpawnContext(multiprocessing.context.SpawnContext):
    """Spawn context whose processes, and only those, use ``executable``."""

    def __init__(self, executable):
        self.scoped_executable = executable

    def Process(self, *args, **kwargs):
        process = _ScopedExecutableProcess(*args, **kwargs)
        process._scoped_executable = self.scoped_executable
        return process


def _spawn_context():
    """Spawn context for the evidence pool; pythonw.exe workers on Windows."""
    gui = gui_twin(spawn.get_executable() or sys.executable, os.name == 'nt',
                   sys.prefix != sys.base_prefix, os.path.isfile)
    if gui is None:
        return multiprocessing.get_context('spawn')
    return _ScopedSpawnContext(gui)


def _scan(path):
    from .session_effect import scan_transcript
    try:
        return scan_transcript(path)
    except (OSError, ValueError, TypeError):
        return None


def first_call(path):
    from .first_call_context import observe, transcript
    try:
        return observe(transcript(path), lambda value: round(len(value) / 4)), False
    except (OSError, ValueError, TypeError):
        return None, True


def _scan_chunk(worker, paths):
    return [worker(path) for path in paths]


def batches(items, deadline, max_bytes, worker=_scan):
    """Yield in order while workers scan ahead of the parent's large-file work."""
    workers = min(8, os.cpu_count() or 1)
    position = 0
    pool, futures, next_submit = None, {}, 0
    acquired = not multiprocessing.current_process().daemon and _POOL_GATE.acquire(blocking=False)
    try:
        if acquired:
            pool = ProcessPoolExecutor(max_workers=workers, mp_context=_spawn_context(), initializer=watch_parent)
            while position < len(items) and (deadline is None or time.monotonic() <= deadline):
                while next_submit < len(items) and len(futures) < 128:
                    indexes = []
                    while next_submit < len(items) and len(indexes) < 4 and len(futures) + len(indexes) < 128:
                        if items[next_submit][1].st_size <= max_bytes:
                            indexes.append(next_submit)
                        next_submit += 1
                    if indexes:
                        future = pool.submit(_scan_chunk, worker, [items[index][0] for index in indexes])
                        futures.update({index: (future, offset) for offset, index in enumerate(indexes)})
                path, stat = items[position]
                if stat.st_size <= max_bytes:
                    future, offset = futures.pop(position)
                    result = future.result()[offset]
                else:
                    result = worker(path)
                yield [((path, stat), result)]
                position += 1
    except (OSError, RuntimeError, AssertionError):
        pass
    finally:
        for future, _ in futures.values():
            future.cancel()
        try:
            if pool is not None:
                pool.shutdown(wait=True, cancel_futures=True)
        finally:
            if acquired:
                _POOL_GATE.release()
    if position < len(items):
        while position < len(items) and (deadline is None or time.monotonic() <= deadline):
            batch = items[position:position + 64]
            yield [(item, worker(item[0])) for item in batch]
            position += len(batch)
