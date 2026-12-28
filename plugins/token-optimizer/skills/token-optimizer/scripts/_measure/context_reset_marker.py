"""Publish whole reset markers and serialize competing updates."""
import math
import os
import time


def _clean(parent):
    from .lease_candidate_cleanup import owner_is_gone
    prefix = ".context-reset-"
    deadline = time.monotonic() + 0.01
    try:
        with os.scandir(parent) as entries:
            for entry in entries:
                if time.monotonic() >= deadline:
                    return
                if not entry.name.startswith(prefix) or not entry.name.endswith(".tmp"):
                    continue
                parts = entry.name[len(prefix):-4].split("-")
                if (len(parts) != 2 or not parts[0].isdigit() or len(parts[1]) != 32
                        or any(c not in "0123456789abcdef" for c in parts[1])):
                    continue
                try:
                    if (entry.is_file(follow_symlinks=False) and entry.stat(follow_symlinks=False).st_mtime < time.time() - 86400
                            and owner_is_gone(int(parts[0]))):
                        os.unlink(entry.path)
                except OSError:
                    continue
    except OSError:
        pass


def _pending(marker):
    # The timestamp is in the name. A reader cannot see a half-written value.
    try:
        with os.scandir(marker.with_suffix(".pending")) as entries:
            for item in entries:
                if item.name.endswith(".reset"):
                    stamp = float(item.name[:-6])
                    if math.isfinite(stamp):
                        yield item.path, stamp
    except FileNotFoundError:
        return


def latest(marker):
    # Read the primary last. A concurrent publisher removes tickets only
    # after atomically advancing it past their timestamps.
    try:
        newest = 0.0
        for i, (_, stamp) in enumerate(_pending(marker)):
            if i >= 64:
                return math.inf  # Too much evidence to check on a hook. Allow.
            newest = max(newest, stamp)
        try:
            stamp = float(marker.read_text(encoding="utf-8").strip())
        except FileNotFoundError:
            return newest
        return max(newest, stamp) if math.isfinite(stamp) else math.inf
    except (OSError, ValueError):
        return math.inf


def publish(marker, now, *, wait=True):
    import hashlib
    import uuid
    from hook_provenance import _exclusive
    marker.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    root = marker.parent.parent.parent / "session-store"
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    stripe = hashlib.sha256(str(marker).encode("utf-8")).digest()[0] & 15
    with _exclusive(root / (".context-reset-guard-%x" % stripe), timeout=2.0 if wait else 0) as held:
        if not held:
            directory = marker.with_suffix(".pending")
            directory.mkdir(mode=0o700, exist_ok=True)
            (directory / (repr(now) + ".reset")).touch(mode=0o600)
            return True
        if wait:
            _clean(marker.parent)
        pending = []
        for path, stamp in _pending(marker):
            pending.append(path)
            now = max(now, stamp)
            if len(pending) == 64:
                break
        try:
            previous = float(marker.read_text(encoding="utf-8").strip())
            if math.isfinite(previous):
                now = max(now, previous)
        except (OSError, ValueError):
            pass
        temporary = marker.parent / (".context-reset-%d-%s.tmp" % (os.getpid(), uuid.uuid4().hex))
        fd = os.open(str(temporary), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as output:
                output.write(repr(now))
                if wait:
                    output.flush()
                    os.fsync(output.fileno())
            os.replace(temporary, marker)
            for path in pending:
                try:
                    os.unlink(path)
                except OSError:
                    pass  # A duplicate timestamp cannot move the boundary back.
        finally:
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass
        return True
