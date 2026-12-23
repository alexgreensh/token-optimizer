"""Shared I/O utilities for Token Optimizer hook scripts.

Single source of truth for reading JSON hook input from stdin.
Each hook script runs as a separate subprocess; this module
provides a consistent, bounded stdin reader across all of them.
"""

from __future__ import annotations

import json
import os
import sys
import threading

# The wait for the first byte, and the longest pause allowed while a payload is
# still arriving. A host that opens stdin and then goes silent costs at most this.
_STDIN_TIMEOUT = 0.5
# After this pause a Windows reader checks whether the message is already complete,
# so a host that never closes the pipe costs this and not the whole timeout.
_STDIN_QUIET = 0.02
# Hard ceiling for the whole read. A multi-MB tool result can take longer than
# _STDIN_TIMEOUT to stream on a loaded machine; reading stops only when the host
# goes quiet or this ceiling is reached, never mid-stream at the first 0.5 s.
_STDIN_TOTAL_CAP = 5.0
# Prefetch runs before the dispatcher's own deadline. Leave the rest of
# the hook budget for assignment and the handler.
_PREFETCH_CAP = 0.010
_prefetched = None
_dispatched = False


def trial_file(suffix=".sqlite3"):
    # One cheap existence check in the dispatcher. No config discovery,
    # SQLite import or trial database creation for users who never opt in.
    base = os.environ.get("TOKEN_OPTIMIZER_SNAPSHOT_DIR", "").strip()
    return os.path.join(os.path.expanduser(base or "~/.token-optimizer"), "holdout" + suffix)


def _experiment_active():
    on = bool(os.environ.get("TOKEN_OPTIMIZER_HOLDOUT_JOB")) or os.path.isfile(trial_file(".paused"))
    if not on and not os.environ.get("TOKEN_OPTIMIZER_HOLDOUT"):
        return False
    try:
        from holdout import share
    except ImportError:
        return False  # A copy without the trial module has no trial: the hook runs as usual.
    return on or bool(share())


def prepare_holdout(module_name):
    """Prefetch once so even hooks that act without stdin can be stopped."""
    global _prefetched, _dispatched
    _dispatched = True
    if not _experiment_active():
        return False
    from holdout import bypass_hook
    cap = 5_242_880 + 262_144 if module_name == "posttooluse_runner" else 1_048_576
    _prefetched = _read_payload(cap, allow_preview=module_name in ("posttooluse_runner", "context_intel"),
                                total_cap=_PREFETCH_CAP)
    if not _prefetched:
        from holdout import mark_partial
        mark_partial(os.environ.get("TOKEN_OPTIMIZER_HOLDOUT_JOB"))
        return True
    return bypass_hook(_prefetched)


COMPACT_FALLBACK = (
    "COMPACTION GUIDANCE: Preserve code changes, key decisions, "
    "and file paths. Discard intermediate attempts, explanations, "
    "and verbose tool output."
)


def empty_compaction(module, args):
    """Handle only the empty local store. Preserve stdin for a real lookup."""
    global _prefetched
    guidance = module == "measure" and args == ["dynamic-compact-instructions", "--quiet"]
    clear = module == "read_cache" and args == ["--clear", "--quiet"]
    if not (guidance or clear):
        return False
    if _prefetched is None:
        _prefetched = _read_payload(65536 if guidance else 1_000_000)
    import re
    from plugin_env import resolve_snapshot_dir

    sid = _prefetched.get("session_id")
    if clear:
        sid = str(_prefetched.get("agent_id") or sid or "").strip()
    else:
        sid = sid or os.environ.get("CLAUDE_SESSION_ID", "")
    if not isinstance(sid, str) or sid == "all" or not re.fullmatch(r"[a-zA-Z0-9_-]+", sid):
        return False
    base = resolve_snapshot_dir()
    store = base / "session-store"
    if (store / (sid + ".db")).exists() or (store / (sid + ".spool")).exists():
        return False
    if guidance:
        print(COMPACT_FALLBACK)
    else:
        cache = base / "read-cache"
        if (cache / (sid + ".json")).exists() or (cache / "decisions" / (sid + ".jsonl")).exists():
            return False
    return True


def _preview_limit(limit):
    # Consult the opt-in only when a PostToolUse message reaches the normal
    # cap. One source byte can occupy six bytes in JSON (a Unicode escape).
    from big_noncode_read import MAX_BYTES, is_big_noncode_read_enabled
    return 6 * MAX_BYTES + 262_144 if is_big_noncode_read_enabled() else limit


def _windows_pipe_peek():
    """(fd, peek) for a piped stdin on Windows. peek() is the number of bytes waiting.

    It raises BrokenPipeError once the host has closed its end and everything is
    read. Any other OSError means stdin is no pipe (a file, NUL, the console).
    """
    import _winapi
    import msvcrt
    fd = sys.stdin.fileno()
    handle = msvcrt.get_osfhandle(fd)
    return fd, lambda: _winapi.PeekNamedPipe(handle, 0)[0]


def _whole_object(chunks):
    """Whether these bytes are one complete JSON object, so nothing can follow."""
    if not chunks[-1].rstrip().endswith(b"}"):
        return False
    try:
        return isinstance(json.loads(b"".join(chunks)), dict)
    except (ValueError, RecursionError):
        return False


def _read_stdin_windows(timeout: float = _STDIN_TIMEOUT, max_bytes: int = 1_048_576,
                        allow_preview=False, total_cap=_STDIN_TOTAL_CAP) -> str:
    """What the host sent, also when it never closes the pipe.

    A cut-off message is not valid JSON, so callers treat it as no input.
    """
    import time
    # time.monotonic moves in 15.6 ms steps there before Python 3.13.
    clock = time.perf_counter
    try:
        fd, peek = _windows_pipe_peek()
        peek()
    except BrokenPipeError:
        return ""
    except (ImportError, AttributeError, OSError, ValueError):
        return _read_stdin_thread(timeout, max_bytes, allow_preview, total_cap, clock)
    chunks = []
    total = checked = 0
    limit = max_bytes
    start = last = clock()
    while total < limit:
        # Never read an empty pipe: a waiting read blocks every program that
        # inherits this stdin. Look before the clock: what is there counts.
        try:
            chunk = os.read(fd, min(65536, limit - total)) if peek() else None
        except OSError:
            break  # the host closed its end
        now = clock()
        if chunk:
            chunks.append(chunk)
            total += len(chunk)
            if allow_preview and total == max_bytes:
                limit = _preview_limit(max_bytes)
            last = now
        if now - start >= total_cap or now - last >= timeout:
            break  # the host went quiet: take what arrived
        if chunk:
            continue
        if total != checked and now - last >= _STDIN_QUIET:
            checked = total
            if _whole_object(chunks):
                break
        time.sleep(0.001)
    return b"".join(chunks).decode("utf-8", errors="replace")


def _read_stdin_thread(timeout, max_bytes, allow_preview, total_cap, clock) -> str:
    """The same for a Windows stdin that is no pipe and cannot be asked first."""
    chunks = []
    state = {"done": False, "last": clock()}

    def _reader() -> None:
        try:
            buf = sys.stdin.buffer
            # Past the buffer: a thread still waiting inside it holds its lock,
            # and Python then crashes at exit instead of ending the hook.
            read = getattr(getattr(buf, "raw", None), "read", None) or getattr(buf, "read1", buf.read)
            total = 0
            limit = max_bytes
            while total < limit:
                chunk = read(min(65536, limit - total))
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
                if allow_preview and total == max_bytes:
                    limit = _preview_limit(max_bytes)
                state["last"] = clock()
        except Exception:
            pass
        state["done"] = True

    deadline = state["last"] + total_cap
    t = threading.Thread(target=_reader, daemon=True)
    t.start()
    while not state["done"]:
        remaining = min(deadline, state["last"] + timeout) - clock()
        if remaining <= 0:
            break
        t.join(min(0.05, remaining))
    return b"".join(chunks).decode("utf-8", errors="replace")


def read_stdin_hook_input(max_bytes: int = 1_048_576, *, allow_preview=False) -> dict:
    if _prefetched is not None:
        return dict(_prefetched)
    payload = _read_payload(max_bytes, allow_preview=allow_preview)
    if _dispatched:
        return payload
    # Standalone tool hooks can also be installed without module_runner.
    script = os.path.basename(sys.argv[0]) if sys.argv else ""
    if (payload and script in ("archive_result.py", "refetch_guard.py", "read_cache.py",
                               "posttooluse_runner.py", "bash_compress_hook.py") and _experiment_active()):
        from holdout import bypass_hook, usable_id
        # The original Bash script already records a passive opportunity on
        # a sampled session. Keep that contract outside the dispatcher.
        shadow = (script == "bash_compress_hook.py" and usable_id(payload.get("session_id"))
                  and not os.environ.get("TOKEN_OPTIMIZER_HOLDOUT_JOB")
                  and not os.path.isfile(trial_file(".paused")))
        if bypass_hook(payload) and not shadow:
            # An empty dict means manual CLI input to read_cache --clear,
            # which would clear every session. Stop the standalone hook here.
            raise SystemExit(0)
    return payload


def _read_payload(max_bytes, *, allow_preview=False, total_cap=_STDIN_TOTAL_CAP):
    """Read JSON hook input from stdin non-blocking.

    Returns parsed dict or empty dict on failure.
    Bounds read size to max_bytes (default 1MB for PostToolUse payloads
    that include tool_response). PreToolUse callers can pass a lower cap.
    Works on Unix and Windows.

    C9: if the parsed JSON is valid but NOT a dict (e.g. a list, string, or
    number), prints a loud warning to stderr and returns {}. Callers do
    hook_input.get(...) which would AttributeError on a non-dict; the empty
    dict lets the existing `if not hook_input:` guards catch it.
    """
    try:
        if sys.platform == "win32":
            data = _read_stdin_windows(max_bytes=max_bytes, allow_preview=allow_preview,
                                       total_cap=total_cap)
            oversized = allow_preview and len(data.encode("utf-8")) > max_bytes
        else:
            import os
            import select
            import time
            # First byte and subsequent chunks share one absolute deadline.
            deadline = time.monotonic() + total_cap
            if not select.select([sys.stdin], [], [], min(_STDIN_TIMEOUT, total_cap))[0]:
                return {}
            try:
                fd = sys.stdin.fileno()
            except (OSError, ValueError, AttributeError):
                fd = None
            if fd is not None:
                # select() only guarantees one byte is ready; a blocking
                # read(max_bytes) would then hang until max_bytes or EOF, so a
                # host that writes a partial payload and holds the pipe open
                # defeats the timeout. Read what is actually available in a loop
                # bounded by the same deadline, assembling chunked payloads
                # without ever blocking on a silent pipe past _STDIN_TIMEOUT.
                chunks = []
                total = 0
                limit = max_bytes
                while total < limit:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    if not select.select([sys.stdin], [], [], min(_STDIN_TIMEOUT, remaining))[0]:
                        break  # the host went quiet: take what arrived
                    chunk = os.read(fd, min(65536, limit - total))
                    if not chunk:
                        break  # EOF: host closed stdin, payload complete
                    chunks.append(chunk)
                    total += len(chunk)
                    if allow_preview and total == max_bytes:
                        limit = _preview_limit(max_bytes)
                raw = b"".join(chunks)
            else:
                # Non-fd stdin (e.g. a test double): no pipe to hang on.
                raw = sys.stdin.buffer.read(max_bytes)
                if allow_preview and len(raw) == max_bytes:
                    raw += sys.stdin.buffer.read(_preview_limit(max_bytes) - max_bytes)
            oversized = len(raw) > max_bytes
            # Decode from raw bytes as UTF-8 so a non-UTF-8 host locale can't
            # corrupt or crash on non-ASCII hook payloads (e.g. Hebrew cwd /
            # tool args). Mirrors the Windows path above.
            data = raw.decode("utf-8", errors="replace")
        if not data:
            return {}
        parsed = json.loads(data)
        if not isinstance(parsed, dict):
            # Loud fail + return. A non-dict payload (list, string, number)
            # is a protocol violation; callers would AttributeError on .get().
            print(
                f"[hook_io] stdin JSON is {type(parsed).__name__}, not a dict; "
                f"treating as empty (hook will no-op)",
                file=sys.stderr,
            )
            return {}
        if oversized and parsed.get("tool_name") != "Read":
            return {}
        from runtime_env import detect_runtime
        if detect_runtime() == 'codex':
            import codex_session
            sid = codex_session._safe_session_id(parsed.get('session_id'))
            if sid:
                resolved = codex_session.resolve_session(parsed.get('transcript_path'), sid)
                # Only overwrite on success: resolve_session returns None when
                # the transcript exists but names a different session. Clobbering
                # a valid caller-provided path with None would silently lose the
                # transcript for every hook whose session_id is stale/mismatched.
                if resolved:
                    parsed['transcript_path'] = str(resolved)
        return parsed
    except (OSError, json.JSONDecodeError, ValueError):
        pass
    return {}
