"""Atomic stable version pointer for versioned (semver) plugin installations.

Marketplace upgrades replace ``<base>/<X.Y.Z>/`` with a newer semver directory.
Rather than running ``ls | grep | sort -V | tail`` on every hook invocation,
installers atomically refresh ``<base>/.token-optimizer-current`` to hold the
resolved active version directory (with trailing ``/``). Hooks read that single
line via POSIX shell builtins and fall back to the semver directory scan only
if the pointer is missing or stale (e.g., its target version was deleted).
"""
from __future__ import annotations

import os
from pathlib import Path

POINTER_FILENAME = ".token-optimizer-current"


def pointer_path(version_root: Path) -> Path:
    """Stable pointer path next to versioned install directories."""
    return version_root.parent / POINTER_FILENAME


def refresh_version_pointer(version_root: Path) -> str:
    """Atomically write ``<resolved_version_root>/`` to the sibling pointer file."""
    resolved = version_root.resolve()
    target = pointer_path(version_root)
    payload = f"{resolved}/\n".encode("utf-8")
    try:
        if not target.is_symlink() and target.read_bytes() == payload:
            return f"already current: {target}"
    except OSError:
        pass
    tmp = target.parent / f".{POINTER_FILENAME}.{os.getpid()}.{os.urandom(6).hex()}.tmp"
    try:
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, 0o644)
        os.replace(tmp, target)
        if os.name != "nt":
            try:
                dfd = os.open(str(target.parent), os.O_RDONLY)
                try:
                    os.fsync(dfd)
                finally:
                    os.close(dfd)
            except OSError:
                pass
    except OSError as exc:
        raise ValueError(f"cannot refresh version pointer {target}: {exc}") from exc
    finally:
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
    return f"updated: {target}"


def read_version_pointer(base_dir: Path) -> Path | None:
    """Read and validate the pointer under ``base_dir``, or return None if stale."""
    ptr = base_dir / POINTER_FILENAME
    try:
        if ptr.is_symlink() or not ptr.is_file():
            return None
        raw = ptr.read_text(encoding="utf-8").splitlines()[0].strip()
    except (OSError, IndexError, UnicodeDecodeError):
        return None
    if not raw or not os.path.isabs(raw):
        return None
    candidate = Path(raw)
    if (candidate / "hooks" / "python-launcher.sh").is_file() and (candidate / "hooks" / "run.py").is_file():
        return candidate
    return None
