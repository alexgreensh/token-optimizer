"""Archive rows on Codex sessions: did the rollout ever show the pointer?

The archive hook logs "replaced <tool> (N chars -> M chars)". On a Codex
session the source of truth for what the model saw is the session rollout
(``$CODEX_HOME/sessions/**/rollout-*-<thread id>.jsonl[.zst]``). A row earns
its saving only when a tool output of about M chars sits next to the event in
that rollout. When the rollout covers the event and no such pointer is there
(the full output stayed, or nothing was replaced), the row is void evidence.
Rollouts that end before the event are still being written: no verdict yet.
"""
import io
import json
import re
import shutil
import subprocess
import threading
from datetime import datetime, timedelta
from pathlib import Path
from . import report_work, transcript_stream

_ROW = re.compile(r'^replaced (\S+) \(([\d,]+) chars -> ([\d,]+) chars\)')
_UUID = r'[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}'
# A continued thread keeps its id and writes rollout-<ts>-<id>_<child id>.jsonl.
_ID = re.compile(r'^rollout-.*?-(' + _UUID + r')(?:_' + _UUID + r')*\.jsonl(?:\.zst)?$')
_OUTPUT_TYPES = ('function_call_output', 'custom_tool_call_output', 'mcp_tool_call_output')
WINDOW_SECONDS = 20
REST_BYTES = 4 * 1024 * 1024


def _roots():
    try:
        from runtime_env import codex_home
        home = Path(codex_home())
    except Exception:
        return ()
    return (home / 'sessions', home / 'archived_sessions')


def rollout_index(roots=None):
    """{thread id: [rollout paths]} for every rollout file under the Codex roots."""
    found = {}
    for root in (_roots() if roots is None else roots):
        root = Path(root)
        if not root.is_dir():
            continue
        for pattern in ('*/*/*/rollout-*.jsonl*', 'rollout-*.jsonl*'):
            for path in root.glob(pattern):
                match = _ID.match(path.name)
                if not match or path.is_symlink() or not path.is_file():
                    continue
                found.setdefault(match.group(1).lower(), []).append(path)
    for paths in found.values():
        paths.sort(key=lambda p: (p.stat().st_mtime, str(p)))
    return found


class NoTool(OSError):
    """Nothing on this computer can unpack a .zst log. Another day will not change that."""


def _lines(path):
    """Raw lines of a rollout, one at a time, unpacking .zst. OSError when it cannot be read."""
    path = Path(path)
    if path.suffix != '.zst':
        return transcript_stream.binary_lines(path)
    return _bounded(path)


def _unpacked(path):
    """An open stream of the unpacked log, never the whole of it."""
    try:
        from compression import zstd  # Python 3.14+
        return zstd.open(path, 'rb')
    except ImportError:
        pass
    try:
        import zstandard
        return _Package(zstandard.ZstdDecompressor().stream_reader(path.open('rb'), read_across_frames=True))
    except ImportError:
        pass
    tool = shutil.which('zstd')
    if not tool:
        raise NoTool('no way to unpack .zst')
    return _Tool([tool, '-dc', '--', str(path)])


class _Package(io.BufferedReader):
    """The zstandard package ends quietly where a cut-off file ends. A log ends with a line break, so a last
    line without one is an OSError."""

    def readline(self, size):
        line = super().readline(size)
        if line and len(line) < size and not line.endswith(b'\n'):
            raise OSError('the log is cut off')
        return line


class _Tool:
    """The output of the zstd program. A failure or two minutes without an end is an OSError."""

    def __init__(self, command):
        self.process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.timer = threading.Timer(120, self.process.kill)
        self.timer.daemon = True
        self.timer.start()

    def __enter__(self):
        return self

    def readline(self, size):
        line = self.process.stdout.readline(size)
        if not line and self.process.wait():
            raise OSError('zstd stopped early')
        return line

    def __exit__(self, *_error):
        self.timer.cancel()
        self.process.stdout.close()
        if self.process.poll() is None:
            self.process.kill()
        self.process.wait()


def _bounded(path):
    try:
        yield from transcript_stream._raw_binary_lines(_unpacked(path))
    except OSError:
        raise
    except Exception as exc:  # each library has an error of its own for a broken file
        raise OSError('the log cannot be unpacked') from exc


def _local(stamp):
    return datetime.fromisoformat(str(stamp).replace('Z', '+00:00')).astimezone().replace(tzinfo=None)


def outputs(path):
    """read(path), or None when it cannot be read."""
    try:
        return read(path)
    except OSError:
        return None


def read(path):
    """([(local dt, text chars, serialized chars)], last record local dt). OSError when it cannot be read to its end."""
    out, last, unread = [], None, 0
    for line in _lines(path):
        unread += len(line)
        if unread >= REST_BYTES:
            report_work.checkpoint()
            unread = 0
        if b'"timestamp"' not in line:
            continue
        try:
            record = json.loads(line)
            stamp = _local(record.get('timestamp'))
        except (ValueError, TypeError, AttributeError, OverflowError):
            continue
        last = stamp if last is None or stamp > last else last
        if b'call_output' not in line:
            continue
        payload = record.get('payload') if isinstance(record.get('payload'), dict) else {}
        if payload.get('type') not in _OUTPUT_TYPES:
            continue
        compact = payload.get('_optimizer_archive_chars')
        if isinstance(compact, list) and len(compact) == 2:
            out.append((stamp, *compact))
            continue
        value = payload.get('output')
        if isinstance(value, str):
            text = full = len(value)
        else:
            items = value if isinstance(value, list) else []
            text = sum(len(item.get('text') or '') for item in items if isinstance(item, dict))
            full = len(json.dumps(value))
        out.append((stamp, text, full))
    if Path(path).suffix != '.zst' and transcript_stream.needs_resume(path):
        raise OSError('the log has not been read to its end yet')
    return out, last


def _shows_pointer(near, pointer_chars):
    return any(abs(text - pointer_chars) <= max(100, pointer_chars * 0.1)
               or abs(full - pointer_chars) <= max(150, pointer_chars * 0.1)
               for _stamp, text, full in near)


def _near(found, when):
    return [item for item in found if abs((item[0] - when).total_seconds()) <= WINDOW_SECONDS]


def shown_ids(paths, rows):
    """Row ids whose short version stands near them in the thread's rollouts.

    For rows old enough that the logs are finished: each row is judged by itself,
    also one at the very end. OSError when a log cannot be read: that decides nothing.
    """
    found = [item for path in paths for item in read(path)[0]]
    shown = set()
    for ident, timestamp, detail in rows:
        match = _ROW.match(detail or '')
        try:
            near = _near(found, datetime.fromisoformat(timestamp))
        except (ValueError, TypeError):
            continue
        if match and _shows_pointer(near, int(match.group(3).replace(',', ''))):
            shown.add(ident)
    return shown


def void_ids(paths, rows):
    """Row ids the thread's rollouts contradict; None when unreadable or still being written.

    ``rows`` are (id, local ISO timestamp, detail). A row is void when the
    rollouts run past the event and show no pointer-sized output within
    WINDOW_SECONDS of it.
    """
    found, last = [], None
    for path in ([paths] if isinstance(paths, (str, Path)) else paths):
        parsed = outputs(path)
        if parsed is None:
            return None
        found.extend(parsed[0])
        if parsed[1] is not None and (last is None or parsed[1] > last):
            last = parsed[1]
    void = set()
    for ident, timestamp, detail in rows:
        match = _ROW.match(detail or '')
        try:
            when = datetime.fromisoformat(timestamp)
        except (ValueError, TypeError):
            continue
        if not match:
            continue
        if last is None or last < when + timedelta(seconds=WINDOW_SECONDS):
            return None
        pointer = int(match.group(3).replace(',', ''))
        if not _shows_pointer(_near(found, when), pointer):
            void.add(ident)
    return void
