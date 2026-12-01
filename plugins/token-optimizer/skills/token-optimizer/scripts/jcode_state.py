#!/usr/bin/env python3
"""Token Optimizer — JCode adapter state (home resolution + turn ledger).

Contract source: github.com/1jehuang/jcode at commit
fad78080851796461cea6d4a497d249612e8db4f (read, never executed):

- ``crates/jcode-storage/src/lib.rs`` ``jcode_dir()``: ``$JCODE_HOME`` or
  ``~/.jcode``. Config lives at ``<home>/config.toml``; sessions at
  ``<home>/sessions/<id>.json`` plus ``<id>.journal.jsonl``.
- ``crates/jcode-app-core/src/agent/turn_execution.rs`` ``fire_turn_end_hook``:
  the ``turn_end`` observer exports ``JCODE_HOOK_PROMPT_TOKENS`` (optional),
  ``JCODE_HOOK_INPUT_TOKENS``, ``JCODE_HOOK_OUTPUT_TOKENS``,
  ``JCODE_HOOK_CACHE_READ_TOKENS`` (optional) and
  ``JCODE_HOOK_CACHE_WRITE_TOKENS`` (optional), each summed over the assistant
  messages of that turn (``agent/turn_usage.rs``), and only when at least one
  assistant message carried usage.

The ledger stores exactly those fields when they parse as non-negative
integers. A missing or malformed field is left out: it is never filled in,
estimated, or defaulted to zero.

Token Optimizer's JCode data lives in ``<jcode_home>/token-optimizer/``, never
in ``~/.claude``.
"""

from __future__ import annotations

import errno
import json
import math
import os
import re
import secrets
import stat as _stat
import time
from pathlib import Path

TO_JCODE_HOME_ENV = "TOKEN_OPTIMIZER_JCODE_HOME"
JCODE_HOME_ENV = "JCODE_HOME"
LEDGER_NAME = "turns.jsonl"
EVENTS_NAME = "events.jsonl"

# turn_end env suffix -> ledger key. These are the only token fields jcode
# exports; the ledger never derives others (e.g. no "total").
TOKEN_FIELDS = (
    ("PROMPT_TOKENS", "prompt_tokens"),
    ("INPUT_TOKENS", "input_tokens"),
    ("OUTPUT_TOKENS", "output_tokens"),
    ("CACHE_READ_TOKENS", "cache_read_tokens"),
    ("CACHE_WRITE_TOKENS", "cache_write_tokens"),
)

_SESSION_ID_RE = re.compile(r"[^A-Za-z0-9_-]")
_INT_RE = re.compile(r"\d{1,19}")
_MAX_READ_BYTES = 256 * 1024 * 1024
_MAX_LINE_BYTES = 8 * 1024 * 1024


def _fallback_home() -> Path:
    try:
        return Path.home() / ".jcode"
    except (RuntimeError, OSError):
        return Path(os.sep) / ".jcode-unavailable"


def jcode_home() -> Path:
    """Resolve JCode's home: TO override, then ``$JCODE_HOME``, then ``~/.jcode``.

    Both env values go through runtime_env's under-``$HOME`` guard when it is
    importable (the installed payload ships it). Without it, only the default
    ``~/.jcode`` is used, so an unchecked env value is never trusted.
    """
    try:
        from runtime_env import _safe_home, _safe_home_from_env
    except ImportError:
        return _fallback_home()
    fallback = _safe_home() / ".jcode"
    for env_var in (TO_JCODE_HOME_ENV, JCODE_HOME_ENV):
        if os.environ.get(env_var, "").strip():
            return _safe_home_from_env(env_var, fallback)
    return fallback


def config_path(home: Path | None = None) -> Path:
    return (home or jcode_home()) / "config.toml"


def sessions_dir(home: Path | None = None) -> Path:
    return (home or jcode_home()) / "sessions"


def data_dir(home: Path | None = None) -> Path:
    return (home or jcode_home()) / "token-optimizer"


def plugin_dir(home: Path | None = None) -> Path:
    return data_dir(home) / "plugin"


# --- Path containment -------------------------------------------------------
# Everything Token Optimizer writes, reads or deletes for JCode sits below the
# jcode home. Every directory from the home down to the target must be a real
# directory: a symlink or a Windows junction at any level would send a write
# or an rmtree into another directory. The home itself MAY be a link (people
# symlink dotfolders such as ~/.jcode into a dotfiles repo); it is resolved
# once and all work happens under that real path, so a later swap of the home
# link does not redirect anything. A dangling or looping home link is refused.
#
# Windows: os.lstat fills st_reparse_tag (Python 3.8+, so 3.9 sees it) and
# st_file_attributes. A tag with the name-surrogate bit (symlink, junction,
# WSL symlink) is a link. A reparse point whose tag is unreadable is refused
# too. os.path.islink() does not see junctions before 3.12 and
# os.path.isjunction() only exists from 3.12, so neither is used. A reparse
# point without the surrogate bit (e.g. a OneDrive placeholder) is a real
# folder in place and is allowed.

_NAME_SURROGATE = 0x20000000
_FILE_ATTRIBUTE_REPARSE_POINT = 0x400
# fd-relative walk: open each level with O_NOFOLLOW from the fd above, so a
# link swapped in after the check fails the open instead of being followed.
# POSIX only; os.replace is not in supports_dir_fd but os.rename is, and on
# POSIX rename replaces atomically.
# Checked by name: a wrapped os.stat (test guards, profilers) is not the object
# in supports_dir_fd but still forwards dir_fd.
HAS_DIR_FD = (os.name == "posix" and hasattr(os, "O_NOFOLLOW") and hasattr(os, "O_DIRECTORY")
              and {"open", "mkdir", "rename", "unlink", "stat"}
              <= {getattr(f, "__name__", "") for f in os.supports_dir_fd})


class ContainmentError(RuntimeError):
    """A path under the jcode home is a link or escapes the home."""


def is_link_stat(st) -> bool:
    if _stat.S_ISLNK(st.st_mode):
        return True
    tag = getattr(st, "st_reparse_tag", 0) or 0
    if tag & _NAME_SURROGATE:
        return True
    attrs = getattr(st, "st_file_attributes", 0) or 0
    return bool(attrs & _FILE_ATTRIBUTE_REPARSE_POINT) and not tag


def _refuse(path, why: str):
    return ContainmentError(
        f"refusing: {path} {why}. Token Optimizer only writes, reads or deletes in real "
        "folders inside the jcode home; nothing was changed. Replace the link with a real "
        "folder (or remove it) by hand, then re-run.")


def real_home(home: Path) -> Path:
    """The jcode home resolved once. A link is allowed; dangling/looping is not."""
    home = Path(home)
    try:
        st = os.lstat(home)
    except FileNotFoundError:
        return Path(os.path.realpath(home))
    except OSError as exc:
        raise _refuse(home, f"cannot be inspected ({exc})") from exc
    if is_link_stat(st):
        try:
            resolved = home.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise _refuse(home, f"is a jcode home link that does not resolve ({exc})") from exc
        if not resolved.is_dir():
            raise _refuse(home, "is a jcode home link that does not point at a folder")
        return resolved
    if not _stat.S_ISDIR(st.st_mode):
        raise _refuse(home, "is not a folder")
    return Path(os.path.realpath(home))


def pin_home(home) -> Path:
    """The real jcode home for one whole operation: absolute, link resolved
    once. Every later step works below this path, so a home link swapped
    mid-operation cannot redirect it, and a relative ``--home`` never leaks
    into a registered command."""
    return real_home(Path(os.path.abspath(home)))


def _rel_parts(home: Path, target: Path) -> tuple:
    try:
        parts = Path(target).relative_to(Path(home)).parts
    except ValueError as exc:
        raise _refuse(target, f"is not under the jcode home {home}") from exc
    if not parts or any(p in ("", ".", "..") for p in parts):
        raise _refuse(target, f"is not a plain path below the jcode home {home}")
    return parts


def check_contained(home: Path, target: Path, *, final: str = "any") -> Path:
    """Check every level from ``home`` (exclusive) to ``target``; return the
    target under the real home. Missing levels are fine (they will be created
    as real folders). ``final`` is "dir", "file" or "any" for an existing target.
    Raises ContainmentError."""
    home = Path(home)
    rhome = real_home(home)
    parts = _rel_parts(home, target)
    cur, deepest = rhome, rhome
    for i, name in enumerate(parts):
        cur = cur / name
        shown = home.joinpath(*parts[:i + 1])
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            break
        except OSError as exc:
            raise _refuse(shown, f"cannot be inspected ({exc})") from exc
        if is_link_stat(st):
            raise _refuse(shown, "is a symlink or junction")
        last = i == len(parts) - 1
        if not last and not _stat.S_ISDIR(st.st_mode):
            raise _refuse(shown, "is not a folder")
        if last and final == "dir" and not _stat.S_ISDIR(st.st_mode):
            raise _refuse(shown, "is not a folder")
        if last and final == "file" and not _stat.S_ISREG(st.st_mode):
            raise _refuse(shown, "is not a regular file")
        deepest = cur
    real = os.path.realpath(deepest)
    if not is_inside(real, rhome):
        raise _refuse(home.joinpath(*parts), f"resolves outside the jcode home ({real})")
    return rhome.joinpath(*parts)


def is_inside(path, root) -> bool:
    """``path`` is ``root`` or below it. normcase on both sides: NTFS is
    case-insensitive and realpath can return the on-disk casing."""
    path, root = os.path.normcase(str(path)), os.path.normcase(str(root))
    try:
        return os.path.commonpath([path, root]) == root
    except ValueError:  # different drives, or relative vs absolute
        return False


def open_dir_chain(home: Path, target_dir: Path, *, create: bool = False) -> int:
    """POSIX: an fd for ``target_dir`` opened level by level with O_NOFOLLOW
    from the real home, creating missing levels when ``create``. A link at any
    level (even one swapped in after check_contained) fails the open."""
    rhome = real_home(home)
    parts = _rel_parts(home, target_dir) if Path(target_dir) != Path(home) else ()
    if create:
        os.makedirs(rhome, exist_ok=True)
    flags = os.O_RDONLY | os.O_DIRECTORY
    try:
        fd = os.open(str(rhome), flags)
    except OSError as exc:
        raise _refuse(home, f"cannot be opened ({exc})") from exc
    try:
        for i, name in enumerate(parts):
            if create:
                try:
                    os.mkdir(name, dir_fd=fd)
                except FileExistsError:
                    pass
            try:
                nfd = os.open(name, flags | os.O_NOFOLLOW, dir_fd=fd)
            except OSError as exc:
                raise _refuse(Path(home).joinpath(*parts[:i + 1]),
                              f"is not a real folder ({exc.strerror})") from exc
            os.close(fd)
            fd = nfd
    except BaseException:
        os.close(fd)
        raise
    return fd


def _mkdirs_checked(home: Path, target_dir: Path) -> None:
    """Path-based fallback (no dir_fd): create each level, re-check after."""
    rhome = real_home(home)
    os.makedirs(rhome, exist_ok=True)
    cur = rhome
    for name in _rel_parts(home, target_dir):
        cur = cur / name
        try:
            os.mkdir(cur)
        except FileExistsError:
            pass
        check_contained(home, Path(home).joinpath(*cur.relative_to(rhome).parts), final="dir")


def write_file(home: Path, target: Path, data: bytes, mode: int) -> None:
    """Atomically replace ``target`` below ``home`` without following a link
    at any level. Raises ContainmentError or OSError."""
    real = check_contained(home, target, final="file")
    parent = Path(target).parent
    if not HAS_DIR_FD:
        if parent == Path(home):
            os.makedirs(real.parent, exist_ok=True)
        else:
            _mkdirs_checked(home, parent)
        _write_path(real, data, mode)
        return
    fd = open_dir_chain(home, parent, create=True)
    name, tmp = real.name, f".{real.name}.{secrets.token_hex(6)}.tmp"
    try:
        tfd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
        try:
            view = memoryview(data)
            while view:
                view = view[os.write(tfd, view):]
            os.fchmod(tfd, mode)
        finally:
            os.close(tfd)
        os.rename(tmp, name, src_dir_fd=fd, dst_dir_fd=fd)  # replaces a link, never follows it
    except BaseException:
        try:
            os.unlink(tmp, dir_fd=fd)
        except OSError:
            pass
        raise
    finally:
        os.close(fd)


def _write_path(path: Path, data: bytes, mode: int) -> None:
    import tempfile
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.chmod(tmp, mode)
        os.replace(tmp, path)  # swaps a symlink at dest, never follows it
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class UnreadableError(OSError):
    """A file below the jcode home exists but is not a readable regular file."""


def _unreadable(path, why: str):
    return UnreadableError(f"{path} {why}; it was not read")


def open_regular(home: Path, target: Path, *, max_bytes: int | None = None):
    """An fd for the regular file ``target`` below ``home``, verified through
    the opened handle (never re-opened by name), or None when it is absent.

    The open is nonblocking, so a FIFO cannot stall the caller before fstat
    rejects it. Raises ContainmentError for a link at any level (including one
    swapped in after the check) and UnreadableError for a file that is not
    regular, cannot be inspected, or is larger than ``max_bytes``."""
    real = check_contained(home, target, final="any")
    flags = (os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
             | getattr(os, "O_BINARY", 0))
    if HAS_DIR_FD:
        try:
            dfd = open_dir_chain(home, Path(target).parent)
        except ContainmentError:
            if not os.path.lexists(real.parent):
                return None
            raise
        try:
            fd = os.open(real.name, flags, dir_fd=dfd)
        except FileNotFoundError:
            return None
        except OSError as exc:
            if os.path.lexists(real) and is_link_stat(os.lstat(real)):
                raise _refuse(target, "is a symlink or junction") from exc
            raise _unreadable(target, f"cannot be opened ({exc.strerror})") from exc
        finally:
            os.close(dfd)
        before = None
    else:
        try:
            before = os.lstat(real)
        except FileNotFoundError:
            return None
        if is_link_stat(before):
            raise _refuse(target, "is a symlink or junction")
        try:
            fd = os.open(str(real), flags)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise _unreadable(target, f"cannot be opened ({exc.strerror})") from exc
    try:
        st = os.fstat(fd)
        if before is not None and (st.st_dev, st.st_ino) != (before.st_dev, before.st_ino):
            raise _refuse(target, "changed while it was being opened")
        if not _stat.S_ISREG(st.st_mode):
            raise _unreadable(target, "is not a regular file")
        if max_bytes is not None and st.st_size > max_bytes:
            raise _unreadable(target, f"is larger than {max_bytes} bytes")
        _restore_blocking(fd, flags)
    except BaseException as exc:
        os.close(fd)
        if isinstance(exc, (ContainmentError, UnreadableError)) or not isinstance(exc, OSError):
            raise
        raise _unreadable(target, f"cannot be inspected ({exc})") from exc
    return fd


def _restore_blocking(fd: int, flags: int) -> None:
    """Undo O_NONBLOCK after fstat proved a regular file. Only when it was set:
    Windows has no O_NONBLOCK, and its os.set_blocking (Python 3.12+) works on
    pipes only, so on a regular file it raises. Never raises."""
    if not flags & getattr(os, "O_NONBLOCK", 0) or not hasattr(os, "set_blocking"):
        return
    try:
        os.set_blocking(fd, True)
    except OSError:
        pass


def read_file(home: Path, target: Path, *, max_bytes: int | None = None):
    """(bytes, permission bits) of a regular file below ``home``, read through
    one verified handle; None when absent. Raises like open_regular."""
    fd = open_regular(home, target, max_bytes=max_bytes)
    if fd is None:
        return None
    with os.fdopen(fd, "rb") as fh:
        mode = os.fstat(fh.fileno()).st_mode & 0o777
        return fh.read(), mode


def write_new_file(home: Path, target: Path, data: bytes, mode: int) -> None:
    """Create ``target`` below ``home``; never replaces an existing file (or
    link). Used for backups, so a second backup cannot overwrite the first."""
    real = check_contained(home, target, final="file")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    if HAS_DIR_FD:
        dfd = open_dir_chain(home, Path(target).parent, create=True)
        try:
            fd = os.open(real.name, flags, mode, dir_fd=dfd)
        finally:
            os.close(dfd)
    else:
        _mkdirs_checked(home, Path(target).parent)
        fd = os.open(str(real), flags, mode)
    try:
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view):]
    finally:
        os.close(fd)


class SwapConflict(RuntimeError):
    """``target`` was not the expected bytes; it was left exactly as found."""


# errno values meaning "this file system cannot hard-link here"; a backup is
# then written from the planned bytes instead.
_NO_LINK = {getattr(errno, n) for n in ("EPERM", "EACCES", "ENOTSUP", "EOPNOTSUPP", "EXDEV",
                                        "EMLINK", "ENOSYS") if hasattr(errno, n)}


def replace_if_unchanged(home: Path, target: Path, backup: Path | None, expect, data: bytes,
                         mode: int) -> None:
    """Replace ``target`` with ``data`` only if it still holds ``expect`` (None:
    absent). The only step that touches ``target`` is one os.replace of a
    complete temporary file, so at every instant (error or kill included) it
    holds complete bytes, old or new. Before that, ``backup`` (when given and
    ``expect`` is not None) is a hard link to the live file, so a save that
    rewrites it in place still reaches the backup; where links are not
    supported it is written from ``expect``. Then the live bytes are compared
    with ``expect``: a mismatch removes our temp file and backup, leaves
    ``target`` as found and raises SwapConflict. Links are never followed."""
    target = Path(target)
    real = check_contained(home, target, final="file")
    tmp_name = f".{real.name}.{secrets.token_hex(6)}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    dfd = bfd = None
    made_backup = made_tmp = False
    if HAS_DIR_FD:
        dfd = open_dir_chain(home, target.parent, create=True)
        tloc, live = (tmp_name, dfd), (real.name, dfd)
    else:
        if target.parent == Path(home):
            os.makedirs(real.parent, exist_ok=True)
        else:
            _mkdirs_checked(home, target.parent)
        tloc, live = (str(real.parent / tmp_name), None), (str(real), None)
    bloc = None

    def _unlink(loc):
        try:
            os.unlink(loc[0], dir_fd=loc[1]) if loc[1] is not None else os.unlink(loc[0])
        except OSError:
            pass

    try:
        fd = os.open(tloc[0], flags, 0o600, dir_fd=tloc[1]) if tloc[1] is not None \
            else os.open(tloc[0], flags, 0o600)
        made_tmp = True
        try:
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view):]
            if hasattr(os, "fchmod"):
                os.fchmod(fd, mode)
            os.fsync(fd)
        finally:
            os.close(fd)
        if not hasattr(os, "fchmod"):  # Windows: no dir_fd here, tloc is a path
            os.chmod(tloc[0], mode)
        if backup is not None and expect is not None:
            breal = check_contained(home, backup, final="file")
            if HAS_DIR_FD:
                bfd = open_dir_chain(home, Path(backup).parent, create=True)
                bloc = (breal.name, bfd)
            else:
                _mkdirs_checked(home, Path(backup).parent)
                bloc = (str(breal), None)
            try:
                if dfd is not None:
                    os.link(live[0], bloc[0], src_dir_fd=dfd, dst_dir_fd=bfd, follow_symlinks=False)
                else:
                    os.link(live[0], bloc[0], follow_symlinks=False)
                made_backup = True
            except FileNotFoundError:
                raise SwapConflict(f"{target} was removed while this ran; it was not modified") from None
            except FileExistsError:
                raise SwapConflict(f"{backup} already exists; {target} was not modified") from None
            except OSError as exc:
                if exc.errno not in _NO_LINK:
                    raise
                write_new_file(home, Path(backup), expect, 0o600)
                made_backup = True
        got = read_file(home, target)
        if (None if got is None else got[0]) != expect:
            raise SwapConflict(f"{target} changed while this ran; it was not modified")
        # The instant between that comparison and this replace remains: a save
        # landing exactly there is replaced (the backup keeps the compared bytes).
        if dfd is not None:
            os.replace(tloc[0], live[0], src_dir_fd=dfd, dst_dir_fd=dfd)
        else:
            os.replace(tloc[0], live[0])
        made_tmp = False
    except BaseException:
        if made_backup:
            _unlink(bloc)
        raise
    finally:
        if made_tmp:
            _unlink(tloc)
        for fd_ in (dfd, bfd):
            if fd_ is not None:
                os.close(fd_)


def remove_files(home: Path, target_dir: Path, names) -> dict:
    """Remove the named files (and their ``__pycache__`` entries) from the
    real folder ``target_dir`` below ``home``, then the folder only if empty.

    Everything runs relative to a handle on that folder opened level by level
    without following links, so nothing outside it can be removed. Files the
    user added stay. Windows has no dir_fd: there the folder is pinned by an
    open file inside it instead (see _remove_files_pinned). Without either
    guarantee (a POSIX build without dir_fd) nothing is removed and
    ``left_in_place`` is True."""
    out = {"removed": [], "kept": [], "dir_removed": False, "left_in_place": False}
    real = check_contained(home, target_dir, final="dir")
    if not os.path.lexists(real):
        return out
    if not HAS_DIR_FD:
        if HAS_PIN_REMOVAL:
            return _remove_files_pinned(home, Path(target_dir), names, out)
        out["left_in_place"] = True
        return out
    stems = tuple(n[:-3] + "." for n in names if n.endswith(".py"))
    fd = open_dir_chain(home, target_dir)
    try:
        for name in names:
            if _unlink_regular(name, fd):
                out["removed"].append(name)
        try:
            cfd = os.open("__pycache__", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
        except OSError:
            cfd = None
        if cfd is not None:
            try:
                for entry in os.listdir(cfd):
                    if entry.startswith(stems) and entry.endswith(".pyc"):
                        _unlink_regular(entry, cfd)
            finally:
                os.close(cfd)
            try:
                os.rmdir("__pycache__", dir_fd=fd)
            except OSError:
                pass
        out["kept"] = sorted(os.listdir(fd))
    finally:
        os.close(fd)
    if not out["kept"]:
        pfd = open_dir_chain(home, Path(target_dir).parent)
        try:
            os.rmdir(Path(target_dir).name, dir_fd=pfd)
            out["dir_removed"] = True
        except OSError:
            pass
        finally:
            os.close(pfd)
    return out


# Windows has no dir_fd. There, a file held open inside a folder makes Windows
# refuse to rename or remove that folder or any folder above it, so while a
# pin file is open in the plugin folder the checked path cannot be swapped
# for a junction. The pin is a fresh file with a random name, opened
# exclusively by us: wherever it lands, removing it can only remove our own
# file. Every unlink still re-checks the whole chain right before it.
HAS_PIN_REMOVAL = os.name == "nt"


def _remove_files_pinned(home: Path, target_dir: Path, names, out: dict) -> dict:
    pin_name = f".to-uninstall.{secrets.token_hex(8)}.pin"
    pin_path = check_contained(home, target_dir / pin_name, final="file")
    flags = (os.O_RDWR | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
             | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOINHERIT", 0))
    pin = os.open(str(pin_path), flags, 0o600)
    try:
        # Our pin must sit in the folder as checked now (the random name is
        # proof enough: file ids from fstat and lstat differ across Windows
        # Pythons, so they are not compared).
        real = check_contained(home, target_dir, final="dir")
        here = check_contained(home, target_dir / pin_name, final="file")
        if not os.path.lexists(here):
            raise _refuse(target_dir, "changed while it was being emptied")
        stems = tuple(n[:-3] + "." for n in names if n.endswith(".py"))
        for name in names:
            if _unlink_checked(home, target_dir / name):
                out["removed"].append(name)
        cache = target_dir / "__pycache__"
        try:
            creal = check_contained(home, cache, final="dir")
            entries = os.listdir(creal) if os.path.lexists(creal) else None
        except (OSError, ContainmentError):
            entries = None
        if entries is not None:
            for entry in entries:
                if entry.startswith(stems) and entry.endswith(".pyc"):
                    _unlink_checked(home, cache / entry)
            try:
                os.rmdir(check_contained(home, cache, final="dir"))
            except OSError:
                pass
        out["kept"] = sorted(n for n in os.listdir(real) if n != pin_name)
    finally:
        os.close(pin)
        try:
            os.unlink(pin_path)  # random name, created by us: only ever our own file
        except OSError:
            pass
    if not out["kept"]:
        try:
            os.rmdir(check_contained(home, target_dir, final="dir"))
            out["dir_removed"] = True
        except OSError:
            pass
    return out


def _unlink_checked(home: Path, target: Path) -> bool:
    """Path-based unlink of a regular file after re-checking every level."""
    real = check_contained(home, target, final="any")
    try:
        st = os.lstat(real)
    except FileNotFoundError:
        return False
    if is_link_stat(st) or not _stat.S_ISREG(st.st_mode):
        return False
    os.unlink(real)
    return True


def _unlink_regular(name: str, dfd: int) -> bool:
    try:
        st = os.stat(name, dir_fd=dfd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    if not _stat.S_ISREG(st.st_mode):
        return False
    os.unlink(name, dir_fd=dfd)
    return True


def sanitize_session_id(value) -> str:
    if not isinstance(value, str):
        return "unknown"
    cleaned = _SESSION_ID_RE.sub("", value)[:128]
    return cleaned or "unknown"


def parse_count(value):
    """A non-negative int from a jcode decimal string, else None (never 0)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str) and _INT_RE.fullmatch(value.strip()):
        return int(value.strip())
    return None


def valid_ts(ts) -> bool:
    """A real epoch number: not a bool, not NaN or infinity."""
    return not isinstance(ts, bool) and isinstance(ts, (int, float)) and math.isfinite(ts)


def turn_record(env, payload=None, now=None) -> dict:
    """Build one ledger row from a ``turn_end`` hook environment.

    ``env`` maps ``JCODE_HOOK_*`` names to strings. ``payload`` is the parsed
    ``JCODE_HOOK_PAYLOAD`` object (lower-case keys, string values), used only
    when an env var is absent. The assistant text, error text and working
    directory are not stored: they can carry user data or credentials (a
    checkout path can embed a token) and no figure depends on them.
    """
    payload = payload if isinstance(payload, dict) else {}

    def get(suffix):
        value = env.get("JCODE_HOOK_" + suffix)
        if value is None:
            value = payload.get(suffix.lower())
        return value

    row = {
        "ts": time.time() if now is None else now,
        "event": "turn_end",
        "session_id": sanitize_session_id(get("SESSION_ID")),
    }
    status = get("STATUS")
    if status in ("ok", "error"):
        row["status"] = status
    model = get("MODEL")
    if isinstance(model, str) and model.strip():
        row["model"] = model.strip()[:200]
    duration = parse_count(get("DURATION_MS"))
    if duration is not None:
        row["duration_ms"] = duration
    usage = {}
    for suffix, key in TOKEN_FIELDS:
        count = parse_count(get(suffix))
        if count is not None:
            usage[key] = count
    # turn_usage.rs reports input/output together or not at all; a row with
    # neither is a turn with no provider usage, not a zero-token turn.
    if "input_tokens" in usage and "output_tokens" in usage:
        row["usage"] = usage
    row["source"] = "jcode_turn_end_hook"
    return row


def append_jsonl(path: Path, row: dict, home: Path | None = None) -> bool:
    """Append one JSON line with a single write. Never raises.

    With ``home``, every level from the jcode home down to ``path`` must be a
    real folder (see check_contained); otherwise nothing is written."""
    try:
        line = (json.dumps(row, sort_keys=True, default=str) + "\n").encode("utf-8")
        # O_BINARY: a Windows text-mode fd turns "\n" into "\r\n" inside the
        # CRT and may split one row over several writes.
        flags = (os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
                 | getattr(os, "O_BINARY", 0))
        if home is not None:
            real = check_contained(home, path, final="file")
            if HAS_DIR_FD:
                dfd = open_dir_chain(home, Path(path).parent, create=True)
                try:
                    fd = os.open(real.name, flags, 0o600, dir_fd=dfd)
                finally:
                    os.close(dfd)
            else:
                _mkdirs_checked(home, Path(path).parent)
                if os.path.lexists(real) and is_link_stat(os.lstat(real)):
                    return False
                fd = os.open(str(real), flags, 0o600)
        else:
            # O_NOFOLLOW does not exist on Windows; refuse a link (a junction
            # too, which is_symlink misses) so the ledger never writes through one.
            if os.path.lexists(path) and is_link_stat(os.lstat(path)):
                return False
            path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(path), flags, 0o600)
        try:
            os.write(fd, line)
        finally:
            os.close(fd)
        return True
    except (OSError, ContainmentError):
        return False


def iter_jsonl(path: Path, home: Path, *, max_bytes: int | None = None):
    """Stream the rows of a JSONL file below ``home``; malformed or overlong
    lines are skipped, never guessed at. No row list is built, so a large
    ledger is read in full rather than shown as empty.

    The file is opened (and verified) before this returns: an absent file
    gives no rows, a link raises ContainmentError, and a file that exists but
    is not a readable regular file (a FIFO, a folder, an I/O error, over
    ``max_bytes``) raises UnreadableError, also mid-read, so the caller can
    tell an unreadable history from an empty one."""
    fd = open_regular(home, path, max_bytes=max_bytes)
    if fd is None:
        return iter(())
    return _iter_rows(os.fdopen(fd, "rb"), path)


def _iter_rows(fh, path):
    with fh:
        while True:
            try:
                line = fh.readline(_MAX_LINE_BYTES + 1)
                if len(line) > _MAX_LINE_BYTES:  # skip the rest of an overlong line
                    while line and not line.endswith(b"\n"):
                        line = fh.readline(_MAX_LINE_BYTES)
                    continue
            except OSError as exc:
                raise _unreadable(path, f"stopped reading ({exc})") from exc
            if not line:
                return
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line.decode("utf-8", errors="replace"))
            except ValueError:
                continue
            if isinstance(obj, dict):
                yield obj


def read_jsonl(path: Path, home: Path | None = None) -> list:
    """Rows of a JSONL file (at most _MAX_READ_BYTES); a file that cannot be
    read gives []. With ``home``, a link at any level from the jcode home down
    raises ContainmentError instead of reading another directory's file."""
    if home is not None:
        try:
            return list(iter_jsonl(path, home, max_bytes=_MAX_READ_BYTES))
        except UnreadableError:
            return []
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        if is_link_stat(os.lstat(path)):
            return []
        fd = os.open(str(path), flags)
    except OSError:
        return []
    try:
        st = os.fstat(fd)
        ok = _stat.S_ISREG(st.st_mode) and st.st_size <= _MAX_READ_BYTES
    except OSError:
        ok = False
    if ok:
        _restore_blocking(fd, flags)
    if not ok:
        os.close(fd)
        return []
    try:
        return list(_iter_rows(os.fdopen(fd, "rb"), path))
    except UnreadableError:
        return []


def ledger_iter(home: Path | None = None):
    """Stream ledger rows (see iter_jsonl for what raises)."""
    home = home if home is not None else jcode_home()
    return iter_jsonl(data_dir(home) / LEDGER_NAME, home)


def ledger_rows(home: Path | None = None) -> list:
    """Ledger rows as a list. Raises ContainmentError when a level is a link,
    UnreadableError when the ledger exists but cannot be read."""
    return list(ledger_iter(home))


def summarize_ledger(rows, since_ts=None) -> dict:
    """Sum the ledger's real token fields. Optional fields keep their own
    coverage counts so a partial cache sum is never read as a full one."""
    out = {
        "turns": 0,
        "turns_with_usage": 0,
        "turns_error": 0,
        "sessions": 0,
        "models": {},
        "input_tokens": 0,
        "output_tokens": 0,
        "prompt_tokens": 0,
        "prompt_tokens_turns": 0,
        "cache_read_tokens": 0,
        "cache_read_turns": 0,
        "cache_write_tokens": 0,
        "cache_write_turns": 0,
        "first_ts": None,
        "last_ts": None,
    }
    sessions = set()
    for row in rows:
        if row.get("event") != "turn_end":
            continue
        ts = row.get("ts")
        if not valid_ts(ts):
            continue
        if since_ts is not None and ts < since_ts:
            continue
        out["turns"] += 1
        out["first_ts"] = ts if out["first_ts"] is None else min(out["first_ts"], ts)
        out["last_ts"] = ts if out["last_ts"] is None else max(out["last_ts"], ts)
        sessions.add(row.get("session_id") or "unknown")
        if row.get("status") == "error":
            out["turns_error"] += 1
        usage = row.get("usage")
        if not isinstance(usage, dict):
            continue
        inp, outp = parse_count(usage.get("input_tokens")), parse_count(usage.get("output_tokens"))
        if inp is None or outp is None:
            continue
        out["turns_with_usage"] += 1
        out["input_tokens"] += inp
        out["output_tokens"] += outp
        model = row.get("model") or "unknown"
        out["models"][model] = out["models"].get(model, 0) + 1
        for key, cov in (("prompt_tokens", "prompt_tokens_turns"),
                         ("cache_read_tokens", "cache_read_turns"),
                         ("cache_write_tokens", "cache_write_turns")):
            value = parse_count(usage.get(key))
            if value is not None:
                out[key] += value
                out[cov] += 1
    out["sessions"] = len(sessions)
    return out
