"""Warm hook worker: the ordinary hook code, minus the interpreter start.

One process per user and plugin root. It imports the standard library modules
the hooks need, keeps their compiled code in memory, then forks a few children
that wait on a private Unix socket. Each child runs exactly one hook firing and
exits, the way a hook process does.

What is warm, and why that cannot change a result:
  * standard library modules, for the interpreter that started this worker;
  * compiled code of plugin files, used only while the file on disk still has
    the same identity, size and timestamps (checked at every import);
  * the regular expression cache.
No plugin module object survives into a child. Module bodies run from scratch
per firing, against that firing's own environment, directory and parent, so
import-time settings are read when they always were.

The entry point is run.py itself (or fast_dispatch.py where the launcher uses
it), with the same argv. There is no second implementation of any hook.

State machine and invariants: docs/state-machines/hook-worker.md. Client: hook_client.pl.
"""
from __future__ import annotations

import array
import errno
import gc
import io
import os
import select
import signal
import socket
import struct
import sys
import time

MAGIC = b"TOHW3"
IDLE_CHILDREN = 3
MAX_BUSY = 16
IDLE_EXIT_S = 1800.0
# A worker nobody came back to (a one-off command, a test home) leaves early.
PROVEN_AFTER = 3
UNPROVEN_EXIT_S = 90.0
CHECK_S = 15.0
# Workers in one folder. A version manager's stand-in gives every project its
# own worker, so without this each project visited holds four processes for half
# an hour. The least recently used one leaves, but not while it is in use.
MAX_WORKERS = 4
IN_USE_S = 60.0
HEADER_WAIT_S = 1.0
MAX_HEADER = 4 * 1024 * 1024
MAX_LEARNED = 500
COMPILE_WAIT_S = 180.0
# A different value changes how the interpreter itself starts, which a running
# worker cannot redo. The last one names the macOS app whose privacy permissions
# a process has. A request that differs goes the ordinary way.
_START_ENV = ("PYTHON", "LD_", "DYLD_", "LC_", "LANG", "PYENV_", "MISE_", "ASDF_",
              "TOKEN_OPTIMIZER_PYTHON", "__CFBundleIdentifier")
# Set by the launcher or by run.py on the ordinary path, so never a difference.
_LAUNCHER_ENV = {"PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
_NOT_START_ENV = {"PYTHONUTF8", "PYTHONIOENCODING", "PYTHONPYCACHEPREFIX"}
_PLUGIN_WARM = (
    "hook_io", "hook_runtime", "process_identity", "runtime_env", "plugin_env",
    "measure", "archive_result", "bash_compress_hook", "context_intel",
    "read_cache", "refetch_guard", "codemap_hint", "session_end", "thrash_guard",
    "compression_log", "codex_hook_bridge", "codex_command_compress",
    "hook_read_fast", "hook_posttool_fast", "hook_lifecycle_fast",
    "hook_checkpoint_fast", "hook_quality_fast", "hook_fast_reset",
    "hook_state_markers", "hook_bg_queue", "hook_dynamic_compact",
    "activity_tracker", "bash_compress", "carry_block_shrink",
    "carry_result_shrink", "codemap_ledger", "codemap_reread",
    "command_compress_extra", "command_filters", "context_delivery",
    "context_pressure", "coverage_funnel", "delta_diff", "emit_safety_gate",
    "hook_fastpath", "hook_heal", "hook_late_output", "hook_provenance",
    "injection", "large_output_policy", "pipe_file_compress",
    "pipeline_analyzer", "post_run_classify", "preserved_reinject",
    "quality_cache_gate", "read_delivery", "read_evidence", "routing_advisor",
    "settings_backup", "shipped_hook_templates", "structure_map",
    "js_ts_strip",
    "visibility_rule",
    "_measure.checkpoint_direction", "_measure.cold_guard",
    "_measure.config_cache", "_measure.history_migration",
    "_measure.keepwarm_budget", "_measure.keepwarm_linux",
    "_measure.keepwarm_rearm", "_measure.keepwarm_safety",
    "_measure.mcp_archive_tripwire", "_measure.poc_commands",
    "_measure.project_md_walk", "_measure.pt_resume_cues",
    "_measure.setup_budget_monitor", "_measure.structure_funnel",
)
_STDLIB_WARM = (
    "argparse", "ast", "base64", "collections", "concurrent.futures",
    "contextlib", "copy", "csv", "ctypes", "ctypes.util", "ctypes._layout",
    "dataclasses", "datetime",
    "difflib", "fcntl", "fnmatch", "functools", "getpass", "glob", "gzip",
    "hashlib", "heapq", "html", "importlib.util", "inspect", "itertools",
    "json", "math", "pathlib", "platform", "queue", "random", "re", "runpy",
    "secrets", "shlex", "shutil", "sqlite3", "stat", "statistics", "string",
    "subprocess", "tempfile", "textwrap", "threading", "traceback",
    "unicodedata", "urllib.parse", "uuid", "zlib",
)


def _signature(path):
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _file_id(path):
    try:
        st = os.lstat(path)
    except OSError:
        return None
    return (st.st_dev, st.st_ino)


# --------------------------------------------------------------------------- #
# Compiled code cache.
# --------------------------------------------------------------------------- #

def _install_code_cache(root):
    """Serve unmarshalled plugin code while the source file is unchanged."""
    from importlib.machinery import SourceFileLoader

    original = SourceFileLoader.get_code
    prefix = root + os.sep
    cache = {}

    def get_code(self, fullname):
        path = self.path
        if not path.startswith(prefix):
            return original(self, fullname)
        now = _signature(path)
        held = cache.get(path)
        if held is not None and now is not None and held[0] == now:
            return held[1]
        code = original(self, fullname)
        # Only trust a file that did not change while it was being read.
        if now is not None and _signature(path) == now:
            cache[path] = (now, code)
        return code

    SourceFileLoader.get_code = get_code
    return cache


def _entry_code(path):
    from importlib.machinery import SourceFileLoader

    return SourceFileLoader("__main__", path).get_code("__main__")


def _warm(root):
    """Import what hooks import, then forget every plugin module."""
    import importlib
    import re

    # Room for every pattern the hooks use. Full means recompiling, never wrong.
    re._MAXCACHE = max(4096, getattr(re, "_MAXCACHE", 0))
    for name in _STDLIB_WARM:
        try:
            importlib.import_module(name)
        except Exception:
            pass
    keep_env, keep_argv = dict(os.environ), list(sys.argv)
    keep = (list(sys.path), sys.dont_write_bytecode, sys.pycache_prefix)
    scripts = os.path.join(root, "skills", "token-optimizer", "scripts")
    hooks = os.path.join(root, "hooks")
    sys.path[:0] = [scripts, hooks]
    os.environ.setdefault("TOKEN_OPTIMIZER_RUNTIME", "claude")
    os.environ["CLAUDE_PLUGIN_ROOT"] = root
    from importlib.machinery import SourceFileLoader

    # Queue for the one compile of measure.py a cold machine does, like a hook.
    try:
        import module_runner

        if not os.environ.get(module_runner._COLD_COMPILE_WAIT_ENV, "").strip().startswith("-"):
            module_runner._measure_bytecode_ready(scripts, COMPILE_WAIT_S)
    except Exception:
        pass
    for name in ("module_runner", "posttooluse_runner", "sessionstart_runner",
                 "userpromptsubmit_runner", "stop_runner", "precompact_runner"):
        path = os.path.join(hooks, name + ".py")
        if os.path.isfile(path):
            try:
                SourceFileLoader(name, path).get_code(name)
            except Exception:
                pass
    for name in _PLUGIN_WARM:
        if os.path.isfile(os.path.join(scripts, *name.split(".")) + ".py"):
            try:
                importlib.import_module(name)
            except (Exception, SystemExit):
                pass
    sys.path[:], sys.dont_write_bytecode, sys.pycache_prefix = keep
    sys.path_importer_cache.pop(os.getcwd(), None)
    sys.argv[:] = keep_argv
    os.environ.clear()
    os.environ.update(keep_env)
    _forget_plugin(root)


def _forget_plugin(root):
    prefix = root + os.sep
    for name, module in list(sys.modules.items()):
        if name == "__main__" or module is None:
            continue
        origin = getattr(module, "__file__", None) or ""
        paths = [str(p) for p in (getattr(module, "__path__", None) or ())]
        if name != "hook_worker" and (origin.startswith(prefix) or any(p.startswith(prefix) for p in paths)):
            del sys.modules[name]
    tempfile = sys.modules.get("tempfile")
    if tempfile is not None:
        tempfile.tempdir = None


# --------------------------------------------------------------------------- #
# One request, in a single-use child.
# --------------------------------------------------------------------------- #

def _peer_is_us(conn):
    try:
        if sys.platform == "darwin":
            data = conn.getsockopt(0, 1, 76)  # SOL_LOCAL, LOCAL_PEERCRED: struct xucred
            return struct.unpack_from("=II", data)[1] == os.getuid()
        data = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
        return struct.unpack("3i", data)[1] == os.getuid()
    except (OSError, AttributeError, struct.error):
        return False


def _read(conn, count):
    data = bytearray()
    while len(data) < count:
        piece = conn.recv(min(262144, count - len(data)))
        if not piece:
            return None
        data += piece
    return bytes(data)


def _start_env(env):
    return {k: v for k, v in env.items() if k.startswith(_START_ENV) and k not in _NOT_START_ENV}


def _parse(raw, state):
    """The request as a dict, or None when only the ordinary path is exact."""
    parts = raw.split(b"\0")
    if len(parts) < 10 or parts[0] != MAGIC:
        return None
    text = [os.fsdecode(p) for p in parts[1:]]
    root, cwd = text[0], text[1]
    pid, ppid, mask, nice, argc = (int(v) for v in text[2:6] + text[7:8])
    argv, pairs = text[8:8 + argc], text[8 + argc:]
    env = {}
    for pair in pairs:
        key, eq, value = pair.partition("=")
        if not eq or not key:
            return None
        env[key] = value
    if len(argv) != argc or argc < 1 or pid <= 1 or ppid <= 1:
        return None
    if os.path.realpath(root) != state["root"] or _start_env(env) != state["start_env"]:
        return None
    if text[6] != state["pythons"]:
        return None  # the launcher could choose another interpreter there
    # Only the plugin's own hook files, whoever is asking.
    script = os.path.realpath(os.path.join(state["root"], argv[0]))
    if not script.startswith(state["root"] + os.sep) or not os.path.isfile(script):
        return None
    if nice != os.getpriority(os.PRIO_PROCESS, 0) or _signature(os.__file__) != state["stdlib"]:
        return None
    return dict(cwd=cwd, ppid=ppid, umask=mask, argv=argv, env=env, root=root)


def _adopt_parent(ppid):
    """Make this process look like what it stands in for: the host's child."""
    real = os.getpid()
    os.getppid = lambda: ppid if os.getpid() == real else _GETPPID()
    # Ancestor walks start at our pid and ask the kernel for its parent.
    sys._token_optimizer_adopted_parent = (real, ppid)


_GETPPID = os.getppid


def _apply(request, state):
    os.chdir(request["cwd"])
    os.umask(request["umask"])
    os.environ.clear()
    os.environ.update(request["env"])
    os.environ.update(_LAUNCHER_ENV)
    os.environ.update(state["added"])
    for key, value in state["system"].items():
        os.environ.setdefault(key, value)
    time.tzset()
    sys.pycache_prefix = None if sys.flags.isolated else request["env"].get("PYTHONPYCACHEPREFIX") or None
    _adopt_parent(request["ppid"])


def _streams(errors):
    """Fresh streams with the encodings this interpreter chose at its start."""
    sys.stdin = io.open(0, "r", encoding="utf-8", errors=errors[0], closefd=False)
    sys.stdout = io.open(1, "w", encoding="utf-8", errors=errors[1], closefd=False)
    sys.stderr = io.open(2, "w", encoding="utf-8", errors=errors[2], closefd=False, buffering=1)
    sys.__stdin__, sys.__stdout__, sys.__stderr__ = sys.stdin, sys.stdout, sys.stderr


def _watch_client(conn):
    """Cancel like a signalled hook when the client goes away mid-run."""
    import threading

    done = threading.Event()

    def wait():
        try:
            gone = not conn.recv(1)
        except OSError:
            gone = True
        if gone and not done.is_set():
            os.kill(os.getpid(), signal.SIGTERM)

    threading.Thread(target=wait, daemon=True).start()
    return done


def _run_entry(state, argv):
    import types

    entry = state["entry"]
    main = types.ModuleType("__main__")
    main.__file__ = entry
    main.__builtins__ = __builtins__
    sys.modules["__main__"] = main
    run_py = os.path.join(os.path.dirname(entry), "run.py")
    sys.argv = [entry, *argv] if entry == run_py else [entry, run_py, *argv]
    try:
        exec(state["code"](), main.__dict__)
    except SystemExit:
        pass
    except BaseException:
        import traceback

        traceback.print_exc()


def _compiled():
    return [k for k in list(sys.modules["re"]._cache) if k[0] is str and type(k[2]) is int]


def _teach(learn, known):
    """Tell the parent which patterns this firing had to compile, for later
    children. Runs after the client was released. A pattern compiles to the same
    thing anywhere, so this can only save time."""
    for _, pattern, flags in set(_compiled()) - known:
        body = pattern.encode("utf-8", "surrogatepass")
        if len(body) <= 480:  # one write under PIPE_BUF arrives whole
            os.write(learn, struct.pack("!HI", len(body), flags) + body)


def _learn(data):
    import re

    at = count = 0
    while at + 6 <= len(data):
        size, flags = struct.unpack_from("!HI", data, at)
        body, at = data[at + 6:at + 6 + size], at + 6 + size
        try:
            re.compile(body.decode("utf-8", "surrogatepass"), flags)
            count += 1
        except (re.error, ValueError, OverflowError, RecursionError):
            pass
    return count


def _finish():
    """What the interpreter does between the last line of a script and exit."""
    import atexit
    import threading

    for step in (getattr(threading, "_shutdown", None), atexit._run_exitfuncs):
        try:
            step and step()
        except BaseException:
            pass
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except (OSError, ValueError):
            pass


def _take_streams(conn):
    """The client's own stdin, stdout and stderr, moved onto 0, 1 and 2.

    False when the client left before committing. After this returns True the
    hook owns the streams exactly as if the host had started it.
    """
    fds = array.array("i")
    data, extra, _flags, _ = conn.recvmsg(1, socket.CMSG_SPACE(3 * fds.itemsize))
    if data != b"G":
        return False
    for level, kind, payload in extra:
        if level == socket.SOL_SOCKET and kind == socket.SCM_RIGHTS:
            fds.frombytes(payload[:len(payload) - len(payload) % fds.itemsize])
    try:
        if len(fds) != 3:
            raise OSError(errno.EBADF, "descriptors did not arrive")
        for target, fd in enumerate(fds):
            os.dup2(fd, target)
        for fd in fds:
            os.close(fd)
    except OSError:
        conn.sendall(b"X")
        return False
    return True


def _accept(listener, life):
    while True:
        ready = select.select([listener, life], [], [])[0]
        if life in ready:
            return None  # the parent is gone
        try:
            return listener.accept()[0]
        except (BlockingIOError, InterruptedError, ConnectionAbortedError):
            continue


def _offer(conn, state, notify):
    """asked -> offered. None means the client runs the hook the ordinary way."""
    conn.settimeout(HEADER_WAIT_S)
    if not _peer_is_us(conn):
        return None
    head = _read(conn, 4)
    size = struct.unpack("!I", head)[0] if head else 0
    raw = _read(conn, size) if 0 < size <= MAX_HEADER else None
    request = None
    if raw is not None:
        try:
            request = _parse(raw, state)
            if request is not None:
                _apply(request, state)
        except (OSError, ValueError, OverflowError):
            request = None
    conn.sendall(b"N" if request is None else b"R")
    if request is None and _signature(os.__file__) != state["stdlib"]:
        os.write(notify, struct.pack("!cI", b"S", os.getpid()))
    # No limit from here on: a deadline could race with the client's commit.
    conn.settimeout(None)
    return request


def _child(listener, state, notify, life, learn):
    """idle -> asked -> offered -> committed -> exited. Never returns."""
    try:
        gc.enable()
        known = set(_compiled())
        conn = _accept(listener, life)
        if conn is None:
            return
        os.write(notify, struct.pack("!cI", b"A", os.getpid()))
        listener.close()
        request = _offer(conn, state, notify)
        if request is None or not _take_streams(conn):
            return
        try:
            code = state["code"]()
        except (OSError, SyntaxError, ValueError, EOFError):
            conn.sendall(b"X")  # an update is replacing the file; nothing ran
            return
        state["code"] = lambda: code
        os.close(notify)
        os.close(life)
        _streams(state["errors"])
        done = _watch_client(conn)
        _run_entry(state, request["argv"])
        _finish()
        done.set()
        try:
            conn.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        _teach(learn, known)
    except (OSError, ValueError, struct.error):
        pass
    finally:
        os._exit(0)


# --------------------------------------------------------------------------- #
# The parent: keeps idle children ready, never runs a hook.
# --------------------------------------------------------------------------- #

def _detach():
    if os.fork():
        os._exit(0)
    os.setsid()
    if os.fork():
        os._exit(0)
    null = os.open(os.devnull, os.O_RDWR)
    for fd in (0, 1, 2):
        os.dup2(null, fd)
    if null > 2:
        os.close(null)


def _claim(folder, name):
    """The one owner of this socket name, or None. Held until exit."""
    import fcntl

    fd = os.open(os.path.join(folder, name + ".lock"), os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # Lets a person or a test stop exactly this process.
        os.ftruncate(fd, 0)
        os.pwrite(fd, b"%d\n" % os.getpid(), 0)
        return fd
    except OSError:
        os.close(fd)
        return None


def _safe_dir(folder):
    st = os.lstat(folder)
    return (st.st_mode & 0o170000) == 0o040000 and st.st_uid == os.getuid() and not st.st_mode & 0o077


def _crowded(name, since):
    """Whether MAX_WORKERS others were used after ``since`` (time_ns). A
    worker's socket carries the time of its last firing. Names are relative:
    the caller works in the folder."""
    used = 0
    for entry in os.scandir("."):
        if entry.name == name or len(entry.name) != 9 or entry.name[0] != "w":
            continue
        try:
            st = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        used += (st.st_mode & 0o170000) == 0o140000 and st.st_mtime_ns > since
    return used >= MAX_WORKERS


def _leaves_room(name):
    try:
        return _crowded(name, os.stat(name).st_mtime_ns)
    except OSError:
        return False


def _short_route():
    """Whether the launcher started us through fast_dispatch.py. It decides by
    the settings and the Python that every hook of this worker shares, so it
    would start those hooks the same way."""
    frame = sys._getframe()
    while frame is not None:
        if os.path.basename(frame.f_code.co_filename) == "fast_dispatch.py":
            return True
        frame = frame.f_back
    return False


def serve(folder, name):
    here = os.path.dirname(os.path.abspath(__file__))
    if here in sys.path:
        sys.path.remove(here)  # the one entry run.py added to import this module
    root = os.path.dirname(here)
    folder = os.path.abspath(folder)
    if os.name != "posix" or not _safe_dir(folder) or os.sep in name:
        return 0
    # Python adds LC_CTYPE to its own environment in a C locale. The client
    # names what it had, so anything else is the interpreter's own addition and
    # every hook gets it too, as it would from an interpreter of its own.
    named = os.environ.pop("TOKEN_OPTIMIZER_HOOK_WORKER_START", "").split(",")
    pythons = os.environ.pop("TOKEN_OPTIMIZER_HOOK_WORKER_PYTHONS", "")
    seen = _start_env(os.environ)
    start_env = {k: v for k, v in seen.items() if k in named}
    added = {k: v for k, v in seen.items() if k not in named}
    _detach()
    os.chdir(folder)
    if _crowded(name, time.time_ns() - int(IN_USE_S * 1e9)):
        return 0
    lock = _claim(folder, name)
    if lock is None:
        return 0
    root = os.path.realpath(root)
    _install_code_cache(root)
    entry = os.path.join(root, "hooks", "fast_dispatch.py" if _short_route() else "run.py")
    state = dict(root=root, dir=folder, entry=entry, start_env=start_env, added=added,
                 pythons=pythons,
                 # macOS puts this in every framework process.
                 system={k: v for k, v in os.environ.items() if k == "__CF_USER_TEXT_ENCODING"},
                 stdlib=_signature(os.__file__), path=list(sys.path),
                 errors=(sys.stdin.errors, sys.stdout.errors, sys.stderr.errors),
                 code=lambda: _entry_code(entry))
    _entry_code(entry)
    _warm(root)
    import threading
    if threading.active_count() != 1:
        return 0  # forking with a live thread is not safe
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    temp = "%s.%d" % (name, os.getpid())
    listener.bind(temp)
    listener.listen(64)
    listener.setblocking(False)
    os.rename(temp, name)
    # By full path: our working directory would follow a folder that moved.
    address = os.path.join(folder, name)
    mine = _file_id(address)
    try:
        _supervise(listener, state, lock, lambda: _file_id(address) == mine, name)
    finally:
        # A successor may already own the name. Remove only our own socket.
        if _file_id(address) == mine:
            try:
                os.unlink(name)
            except OSError:
                pass
        # Lets the next hook start a successor at once.
        try:
            os.unlink(name + ".try")
        except OSError:
            pass
    return 0


def _supervise(listener, state, lock, reachable, name):
    notify_r, notify_w = os.pipe()
    life_r, life_w = os.pipe()
    # Python resumes select() after a signal, so signals also write to a pipe.
    wake_r, wake_w = os.pipe()
    learn_r, learn_w = os.pipe()
    learned = 0
    for fd in (wake_r, wake_w):
        os.set_blocking(fd, False)
    stop = []
    signal.signal(signal.SIGTERM, lambda *_: stop.append(1))
    signal.signal(signal.SIGCHLD, lambda *_: None)
    signal.set_wakeup_fd(wake_w, warn_on_full_buffer=False)
    gc.collect()
    gc.freeze()
    children, idle = set(), set()
    served = 0
    last = marked = time.monotonic()

    def spawn():
        pid = os.fork()
        if pid:
            children.add(pid)
            idle.add(pid)
            return
        signal.set_wakeup_fd(-1)
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        signal.signal(signal.SIGCHLD, signal.SIG_DFL)
        for fd in (notify_r, life_w, lock, wake_r, wake_w, learn_r):
            os.close(fd)
        _child(listener, state, notify_w, life_r, learn_w)

    while not stop:
        while len(idle) < IDLE_CHILDREN and len(children) < MAX_BUSY + IDLE_CHILDREN:
            spawn()
        ready = select.select([notify_r, wake_r, learn_r], [], [], CHECK_S)[0]
        if wake_r in ready:
            os.read(wake_r, 4096)
        if learn_r in ready:
            data = os.read(learn_r, 1 << 20)
            if learned < MAX_LEARNED:
                learned += _learn(data)
        if notify_r in ready:
            last = time.monotonic()
            news = list(struct.iter_unpack("!cI", os.read(notify_r, 4000)))
            idle.difference_update(pid for kind, pid in news)
            served += sum(kind == b"A" for kind, pid in news)
            if any(kind == b"S" for kind, pid in news):
                break
            if last - marked > 1 and reachable():
                marked = last
                try:
                    os.utime(name)  # the time of last use, for the others
                except OSError:
                    pass
        while children:
            try:
                pid, _ = os.waitpid(-1, os.WNOHANG)
            except ChildProcessError:
                children.clear()
                break
            if not pid:
                break
            children.discard(pid)
            idle.discard(pid)
        limit = IDLE_EXIT_S if served >= PROVEN_AFTER else UNPROVEN_EXIT_S
        if time.monotonic() - last > limit:
            break
        if not ready and not (reachable() and os.path.isfile(state["entry"])):
            break  # our home, socket or plugin version is gone
        if not ready:
            try:
                os.unlink(name + ".slow")  # we are awake: hooks may come back
            except OSError:
                pass
        if not ready and time.monotonic() - last > IN_USE_S and _leaves_room(name):
            break
