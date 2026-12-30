"""The one-writer lock and the safe reader for the skill listing policy files."""
from __future__ import annotations

import json
import os
import stat
import time
from pathlib import Path

TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import Any, Dict, Optional, Tuple

LOCK_FILE_NAME = ".policy.lock"
MAX_POLICY_BYTES = 512 * 1024


class PolicyInvariantError(ValueError):
    """Raised when a policy payload violates a state-machine or safety invariant."""


def _read_regular_json(path: Path, max_bytes: int = MAX_POLICY_BYTES) -> Tuple[Optional[Dict[str, Any]], str]:
    """Read a JSON object without following symlinks. Returns (data_or_None, status)."""
    try:
        st = path.lstat()
    except FileNotFoundError:
        return None, "absent"
    except OSError:
        return None, "unreadable"
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return None, "symlink_or_nonregular"
    if st.st_size > max_bytes or st.st_size <= 0:
        return None, "invalid_size"
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError, RecursionError):
        return None, "corrupt"
    if not isinstance(data, dict):
        return None, "non_object"
    return data, "ok"


class _PolicyWriterLock:
    """One writer of policy.json at a time.

    A system lock on `.policy.writer.lock` picks one process of this version. That one then
    creates LOCK_FILE_NAME, which older versions in open sessions look for, and removes it
    when done: they read any file of that name as a live writer.
    """

    def __init__(self, directory: Path, timeout_s: float = 2.0) -> None:
        self.directory = directory
        self.lock_path = directory / LOCK_FILE_NAME
        self.timeout_s = max(0.05, float(timeout_s))
        self._acquired = False
        self._fd: Optional[int] = None

    def __enter__(self) -> "_PolicyWriterLock":
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.directory.is_symlink():
            raise PolicyInvariantError("symlinked policy directory")
        from hook_provenance import _acquire
        deadline = time.monotonic() + self.timeout_s
        fd = _acquire(self.directory / ".policy.writer.lock", self.timeout_s, busy=False, nofollow=True)
        if fd is False:
            raise TimeoutError("could not acquire skill-listing policy writer lock")
        self._fd = fd  # None on a disk without locks; the file below still keeps others out
        try:
            return self._create_lock_file(deadline)
        except BaseException:
            self._unlock()
            raise

    def _unlock(self) -> None:
        if self._fd is not None:
            from hook_provenance import _unlock
            _unlock(self._fd)
            os.close(self._fd)
            self._fd = None

    def _create_lock_file(self, deadline: float) -> "_PolicyWriterLock":
        while True:
            try:
                fd = os.open(str(self.lock_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(json.dumps({"pid": os.getpid(), "ts": time.time()}))
                    fh.flush()
                    os.fsync(fh.fileno())
                self._acquired = True
                return self
            except FileExistsError:
                from hook_bg_queue import _pid_alive
                try:
                    info, status = _read_regular_json(self.lock_path, max_bytes=4096)
                    if status == "ok" and isinstance(info, dict):
                        owner_pid = int(info.get("pid") or 0)
                        age = time.time() - float(info.get("ts") or 0.0)
                        if (owner_pid > 0 and not _pid_alive(owner_pid)) or age > 120.0:
                            try:
                                self.lock_path.unlink()
                            except OSError:
                                pass
                            continue
                    elif status not in ("ok", "absent") and time.time() - os.lstat(self.lock_path).st_mtime > 120.0:
                        # Its writer died between creating the lock and naming itself in it.
                        self.lock_path.unlink()
                        continue
                except (OSError, ValueError, TypeError):
                    pass
                if time.monotonic() >= deadline:
                    raise TimeoutError("could not acquire skill-listing policy writer lock")
                time.sleep(0.01)

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._acquired:
            try:
                self.lock_path.unlink()
            except OSError:
                pass
            self._acquired = False
        self._unlock()
