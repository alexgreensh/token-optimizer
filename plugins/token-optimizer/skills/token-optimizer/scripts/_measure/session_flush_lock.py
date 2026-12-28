"""Hold the Stop flush singleton until release or process exit, within one time limit."""
import os
import sys
import threading
import time
import uuid

from hook_provenance import _acquire, _unlock
from .lease_candidate_cleanup import owner_is_gone


class _Handle:
    def __init__(self, fd, marker, owner):
        self.fd = fd
        self.marker = marker
        self.owner = owner

    def close(self):
        if self.fd is None:
            return
        try:
            owner_path = self.marker / "owner"
            if owner_path.read_text(encoding="ascii") == self.owner:
                owner_path.unlink()
                self.marker.rmdir()
        except (OSError, UnicodeError):
            pass
        _unlock(self.fd)
        os.close(self.fd)
        self.fd = None

    def __del__(self):
        self.close()


def acquire(facade, max_age_seconds):
    root = facade.SNAPSHOT_DIR
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    fd = _acquire(root / ".session-end-flush.guard", 0)
    if fd is None:
        return None
    marker = root / ".session-end-flush.lock"
    try:
        try:
            marker.mkdir(mode=0o700)
        except FileExistsError:
            limit = 120 if max_age_seconds is None else max_age_seconds
            owner_path = marker / "owner"
            if owner_path.exists():
                try:
                    owner = owner_path.read_text(encoding="ascii").split()
                except UnicodeError:
                    owner = []
                valid_owner = (
                    len(owner) == 2
                    and owner[0].isdigit()
                    and len(owner[1]) == 32
                    and all(c in "0123456789abcdef" for c in owner[1])
                )
                if valid_owner:
                    if not owner_is_gone(int(owner[0])):
                        return None
                else:
                    newest = max(marker.stat().st_mtime, owner_path.stat().st_mtime)
                    if time.time() - newest <= limit:
                        return None
                owner_path.unlink()
            elif time.time() - marker.stat().st_mtime <= limit:
                return None
            # Clean any leftover atomic-publish temp files from a crashed holder before rmdir.
            for entry in marker.iterdir():
                if entry.name.startswith(".owner.") and entry.name.endswith(".tmp"):
                    try:
                        entry.unlink()
                    except OSError:
                        pass
            marker.rmdir()
            marker.mkdir(mode=0o700)
        nonce = uuid.uuid4().hex
        owner = "%d %s" % (os.getpid(), nonce)
        tmp_owner = marker / (".owner.%d.%s.tmp" % (os.getpid(), nonce))
        tmp_owner.write_text(owner, encoding="ascii")
        os.replace(tmp_owner, marker / "owner")
        result = _Handle(fd, marker, owner)
        fd = None
        return result
    except (OSError, UnicodeError):
        return None
    finally:
        if fd is not None:
            _unlock(fd)
            os.close(fd)


def release(handle):
    if handle is not None:
        handle.close()


def _step(thread):
    """The function the flush was in. Reads only code names, never values."""
    frame, step = sys._current_frames().get(thread), None
    while frame is not None:
        code = frame.f_code
        if code.co_name in ("_run_session_end_flush_worker", "run_flush_worker"):
            break
        if not code.co_filename.endswith(("_compat.py", "report_work.py")):
            step = code.co_name
        frame = frame.f_back
    return (step or "start")[:80]


def limit(facade, seconds, args):
    """A worker's deadline. The watchdog ends the process without unwinding, so
    this is the only place that can say where it stopped and pass on the pause."""
    thread = threading.get_ident()

    def stopped():
        facade._record_hook_status(
            "stop_flush", "timed out in %s: refresh hit its %gs time budget and resumes next turn"
            % (_step(thread), seconds))
        if "--keepwarm-parent-pid" in args:
            from . import keepwarm_safety
            keepwarm_safety.pass_on_watch(facade, args[args.index("--session-id") + 1])

    deadline = facade._install_hook_budget(seconds)
    if deadline is not None:
        deadline.report = stopped
    return deadline
