"""The experimental Token Optimizer bar for Hermes Desktop: install, remove, status.

The bar is a Hermes "unified package" (one folder with ``plugin.yaml``, an
empty agent half ``__init__.py`` that Hermes's loader requires, a
``dashboard/`` backend and a ``desktop/plugin.js`` half) installed beside the
main plugin as ``$HERMES_HOME/plugins/token-optimizer-bar/``. Hermes Desktop
copies the desktop half into ``desktop-plugins/`` by itself and removes that
copy when the package folder disappears, so this module never writes there.

It is opt-in twice, as Hermes requires: the backend loads only when
``token-optimizer-bar`` is in ``plugins.enabled``, and the desktop half stays
off until the user turns it on in Capabilities > Plugins.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
from pathlib import Path

BAR_NAME = "token-optimizer-bar"
# Every file the package ships, relative to its folder. Nothing else is copied.
BAR_FILES = ("HERMES-ASSET-LICENSE.txt", "__init__.py", "plugin.yaml", "dashboard/manifest.json",
             "dashboard/plugin_api.py", "desktop/plugin.js")
# What this installer wrote (relative path -> sha256), kept outside the package.
# Uninstall removes only these files, and only while they still hold those bytes.
OWNED_RECORD = ("token-optimizer", "desktop-bar-owned.json")
_REPARSE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
# POSIX: each folder is held open and every step names an entry of that exact folder.
_FDS = all(f in os.supports_dir_fd for f in (os.open, os.mkdir, os.stat, os.rename, os.unlink, os.rmdir)) \
    and hasattr(os, "O_NOFOLLOW") and hasattr(os, "O_DIRECTORY")


def bar_payload_dir(repo_root: Path) -> Path:
    return repo_root / "hermes" / "desktop" / BAR_NAME


def bar_install_dir(hermes_root: Path) -> Path:
    return hermes_root / "plugins" / BAR_NAME


class _Dir:
    """A folder reached from Hermes's root without following a link or Windows reparse
    point at any step. Off POSIX (no dir_fd) each step is lstat-checked instead."""

    def __init__(self, path: Path, fd):
        self.path, self.fd = path, fd

    def name(self, entry: str) -> str:
        return entry if self.fd is not None else str(self.path / entry)

    def lstat(self, entry: str):
        return os.stat(self.name(entry), dir_fd=self.fd, follow_symlinks=False)


def _is_link(st) -> bool:
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & _REPARSE)


def _walk(root: Path, parts, create: bool, opened: list):
    """The folder root/parts..., each component verified; None when one is absent."""
    cur = _Dir(root, os.open(root, os.O_RDONLY | os.O_DIRECTORY) if _FDS else None)
    opened.append(cur)
    return _walk_from(cur, parts, create, opened)


def _walk_from(cur: _Dir, parts, create: bool, opened: list):
    """Like _walk, but below a folder already held open: no step re-resolves its path."""
    for entry in parts:
        path = cur.path / entry
        if create:
            try:
                os.mkdir(cur.name(entry), 0o755, dir_fd=cur.fd)
            except FileExistsError:
                pass
        try:
            st = cur.lstat(entry)
        except FileNotFoundError:
            return None
        if _is_link(st) or not stat.S_ISDIR(st.st_mode):
            raise ValueError(f"{path} is a link or not a folder; remove it by hand.")
        if _FDS:
            try:
                fd = os.open(entry, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=cur.fd)
            except FileNotFoundError:
                return None
            except OSError as exc:
                raise ValueError(f"{path} is a link or not a folder; remove it by hand.") from exc
            cur = _Dir(path, fd)
        else:
            cur = _Dir(path, None)
        opened.append(cur)
    return cur


def _close(opened: list) -> None:
    for d in opened:
        if d.fd is not None:
            os.close(d.fd)


def _regular(d: _Dir, entry: str):
    """lstat of an existing regular file, None when absent; a link or other kind raises."""
    try:
        st = d.lstat(entry)
    except FileNotFoundError:
        return None
    if _is_link(st) or not stat.S_ISREG(st.st_mode):
        raise ValueError(f"{d.path / entry} is a link or not a regular file; remove it by hand.")
    return st


def _read(d: _Dir, entry: str) -> bytes:
    _regular(d, entry)
    with os.fdopen(os.open(d.name(entry), os.O_RDONLY | _NOFOLLOW, dir_fd=d.fd), "rb") as f:
        return f.read()


def _write(d: _Dir, entry: str, data: bytes, mode: int) -> None:
    """Replace d/entry by rename, so an existing link or hard link is never written through."""
    _regular(d, entry)
    tmp = f".{entry}.{os.getpid()}.tmp"
    fd = os.open(d.name(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW, mode, dir_fd=d.fd)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        if d.fd is None:
            os.replace(d.name(tmp), d.name(entry))
        else:
            os.rename(tmp, entry, src_dir_fd=d.fd, dst_dir_fd=d.fd)
    except BaseException:
        try:
            os.unlink(d.name(tmp), dir_fd=d.fd)
        except OSError:
            pass
        raise


def _read_record(hermes_root: Path) -> dict:
    opened: list = []
    try:
        d = _walk(hermes_root, OWNED_RECORD[:-1], False, opened)
        data = json.loads(_read(d, OWNED_RECORD[-1])) if d else {}
    except (OSError, ValueError):
        return {}
    finally:
        _close(opened)
    files = data.get("files") if isinstance(data, dict) else None
    return {rel: h for rel, h in files.items() if isinstance(rel, str) and isinstance(h, str)
            and all(p not in ("", ".", "..") for p in rel.split("/")) and "\\" not in rel and ":" not in rel} \
        if isinstance(files, dict) else {}


def _write_record(hermes_root: Path, files: dict) -> None:
    opened: list = []
    try:
        d = _walk(hermes_root, OWNED_RECORD[:-1], True, opened)
        if files:
            _write(d, OWNED_RECORD[-1], json.dumps({"files": files}, indent=1, sort_keys=True).encode(), 0o644)
        elif _regular(d, OWNED_RECORD[-1]):
            os.unlink(d.name(OWNED_RECORD[-1]), dir_fd=d.fd)
    finally:
        _close(opened)


def _entries(d: _Dir) -> list:
    """What the folder holds, listed through its open handle (by path only off POSIX)."""
    return os.listdir(d.fd if d.fd is not None else d.path)


def _refuse_unowned(pkg: _Dir, owned: dict) -> None:
    """An existing, non-empty package folder with no ownership record is not ours to fill."""
    if owned or not _entries(pkg):
        return
    raise ValueError(
        f"{pkg.path} already exists, is not empty, and has no Token Optimizer ownership record, "
        "so nothing was written. It may be another package or a copy from an earlier Token Optimizer "
        "version. Move or remove that folder by hand, then re-run hermes-install --desktop-bar.")


def install_bar(repo_root: Path, hermes_root: Path, *, dry_run: bool = False) -> dict:
    """Copy the bar package into Hermes's plugins dir. Raises ValueError on failure."""
    payload = bar_payload_dir(repo_root)
    missing = [rel for rel in BAR_FILES if not (payload / rel).is_file()]
    if missing:
        raise ValueError(f"Hermes Desktop bar files missing from {payload}: {', '.join(missing)}.")
    target = bar_install_dir(hermes_root)
    details = {"bar_dir": str(target), "bar_files": list(BAR_FILES)}
    opened: list = []
    try:
        owned = _read_record(hermes_root)
        if dry_run:
            pkg = _walk(hermes_root, ("plugins", BAR_NAME), False, opened)
            if pkg is not None:
                _refuse_unowned(pkg, owned)
            return {**details, "bar_action": "would-install"}
        blobs = {rel: (payload / rel).read_bytes() for rel in BAR_FILES}
        # The package folder is opened once (created only when absent, which writes no file)
        # and checked through that handle; every later write names an entry below the same
        # handle, so a folder swapped in at that path after the check is never written to.
        pkg = _walk(hermes_root, ("plugins", BAR_NAME), True, opened)
        if pkg is None:
            raise ValueError(f"{target} disappeared while installing; re-run hermes-install --desktop-bar.")
        _refuse_unowned(pkg, owned)
        record, kept = dict(owned), []
        for rel, blob in blobs.items():
            *dirs, entry = rel.split("/")
            d = _walk_from(pkg, dirs, True, opened)
            if d is None:
                raise ValueError(f"{target / '/'.join(dirs)} disappeared while installing; "
                                 "re-run hermes-install --desktop-bar.")
            new = hashlib.sha256(blob).hexdigest()
            # Replace only what still holds the bytes we recorded (or already the new ones):
            # a file edited since, or one we never wrote, is the user's and is kept.
            if _regular(d, entry) is not None and hashlib.sha256(_read(d, entry)).hexdigest() not in (owned.get(rel), new):
                kept.append(rel)
                continue
            _write(d, entry, blob, stat.S_IMODE((payload / rel).stat().st_mode) & 0o755)
            # Recorded after each write: a run cut short leaves the new bytes, which the next run accepts.
            record[rel] = new
            _write_record(hermes_root, record)
    except OSError as exc:
        raise ValueError(f"Could not install the Hermes Desktop bar into {target}: {exc}.") from exc
    finally:
        _close(opened)
    if kept:
        return {**details, "bar_action": "installed", "bar_kept": kept,
                "bar_detail": f"kept {', '.join(kept)} in {target}: changed since Token Optimizer wrote it. "
                              "Move it aside and re-run hermes-install --desktop-bar to take the new version."}
    return {**details, "bar_action": "installed"}


def _remove_owned(hermes_root: Path, rel: str, digest: str, opened: list) -> bool:
    """Remove one owned file (and the bytecode Hermes compiled from it). True when gone."""
    *dirs, entry = rel.split("/")
    d = _walk(hermes_root, ("plugins", BAR_NAME, *dirs), False, opened)
    try:
        if d is None or _regular(d, entry) is None:
            return True
    except ValueError:
        return False  # a link or folder now stands there: not ours to touch
    if hashlib.sha256(_read(d, entry)).hexdigest() != digest:
        return False  # changed since we wrote it: the user's now
    os.unlink(d.name(entry), dir_fd=d.fd)
    if entry.endswith(".py"):
        cache = _walk(hermes_root, ("plugins", BAR_NAME, *dirs, "__pycache__"), False, opened)
        stem = entry[:-3] + "."
        for name in (os.listdir(cache.path if cache.fd is None else cache.fd) if cache else ()):
            try:
                if name.startswith(stem) and name.endswith(".pyc") and _regular(cache, name):
                    os.unlink(cache.name(name), dir_fd=cache.fd)
            except ValueError:
                pass
    return True


def uninstall_bar(hermes_root: Path, *, dry_run: bool = False) -> dict:
    """Remove what this installer wrote; leave anything else, and an unowned package, alone.
    Hermes Desktop then drops its own desktop copy once the package folder is gone."""
    target = bar_install_dir(hermes_root)
    details = {"bar_dir": str(target), "bar_existed": target.exists() or target.is_symlink()}
    if not details["bar_existed"]:
        return {**details, "bar_action": "not-found"}
    opened: list = []
    try:
        if _walk(hermes_root, ("plugins", BAR_NAME), False, opened) is None:  # a link raises
            return {**details, "bar_action": "not-found"}
        owned = _read_record(hermes_root)
        if not owned:
            return {**details, "bar_action": "not-owned",
                    "bar_detail": f"{target} has no Token Optimizer ownership record, so it was left as is. "
                                  "It may come from an earlier Token Optimizer version that kept no record; "
                                  "if you no longer want it, remove that folder by hand."}
        if dry_run:
            return {**details, "bar_action": "would-remove"}
        kept = [rel for rel, digest in sorted(owned.items())
                if not _remove_owned(hermes_root, rel, digest, opened)]
        _close(opened)
        opened.clear()
        # Then the folders, deepest first, only when empty.
        folders = {tuple(rel.split("/")[:i]) for rel in owned for i in range(1, rel.count("/") + 1)}
        folders |= {(*f, "__pycache__") for f in folders} | {("__pycache__",)}
        for parts in sorted(folders, key=len, reverse=True) + [()]:
            *up, last = ("plugins", BAR_NAME, *parts)
            d = _walk(hermes_root, up, False, opened)
            try:
                if d is not None:
                    os.rmdir(d.name(last), dir_fd=d.fd)
            except OSError:
                pass  # not empty (local additions) or already gone
        _write_record(hermes_root, {})
    except OSError as exc:
        raise ValueError(f"Could not remove {target}: {exc}. Stop Hermes first, then re-run --uninstall.") from exc
    finally:
        _close(opened)
    if target.exists():
        return {**details, "bar_action": "partly-removed", "bar_kept": kept,
                "bar_detail": f"Removed Token Optimizer's files; kept {target} for files it did not write"
                              + (f" or that changed since ({', '.join(kept)})." if kept else ".")}
    return {**details, "bar_action": "removed"}


def bar_status(repo_root: Path, hermes_root: Path, enabled_in_config: bool) -> dict:
    """What hermes-doctor reports: installed, current with this checkout, allow-listed."""
    target = bar_install_dir(hermes_root)
    if not target.exists():
        return {"installed": False, "state": "not-installed",
                "detail": "Experimental Hermes Desktop bar not installed (opt-in: hermes-install --desktop-bar)."}
    payload = bar_payload_dir(repo_root)
    missing = [rel for rel in BAR_FILES if not (target / rel).is_file()]
    stale = [rel for rel in BAR_FILES if rel not in missing and (payload / rel).is_file()
             and (payload / rel).read_bytes() != (target / rel).read_bytes()]
    if missing:
        state, detail = "broken", f"bar package is missing {', '.join(missing)}; re-run hermes-install --desktop-bar."
    elif stale:
        state, detail = "stale", f"bar files differ from this checkout ({', '.join(stale)}); re-run hermes-install --desktop-bar."
    elif not enabled_in_config:
        state, detail = "not-enabled", f"bar installed but '{BAR_NAME}' is not in plugins.enabled, so its backend does not load."
    else:
        state, detail = "installed", ("bar installed and allow-listed. Turn it on in Hermes Desktop > Capabilities > Plugins; "
                                      "this check cannot see the desktop toggle.")
    return {"installed": True, "state": state, "detail": detail, "missing": missing, "stale": stale}


def desktop_bar_checks() -> list[dict[str, str]]:
    """hermes-doctor's row for the bar: opt-in, so absent is fine."""
    from hermes_install import _config_path, _enabled_in_text, _repo_root  # noqa: PLC0415 (it imports this module)
    from runtime_env import hermes_home  # noqa: PLC0415
    hermes_root = hermes_home()
    try:
        enabled = _enabled_in_text(_config_path(hermes_root).read_text(encoding="utf-8"), BAR_NAME)
    except OSError:
        enabled = False
    result = bar_status(_repo_root(), hermes_root, enabled)
    status = {"not-installed": "OK", "installed": "OK", "not-enabled": "WARN", "stale": "WARN"}.get(result["state"], "FAIL")
    return [{"status": status, "name": "Desktop bar (experimental)", "detail": result["detail"]}]
