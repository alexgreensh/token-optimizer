#!/usr/bin/env python3
"""Shared python-interpreter trust gate for hook installers.

Every adapter persists an absolute interpreter path into a hook command that
fires under the host agent. A writable or foreign-owned interpreter (or one
sitting in a writable directory) is a persistence vector: whoever controls the
bytes controls every future hook invocation. This module is the single gate
all installers share; per-adapter copies were consolidated here so the
semantics cannot drift between adapters.

Pure stat, never runs the target.
"""

from __future__ import annotations

import os
import stat as _stat
import sys
from functools import lru_cache


def py_trust_reason(p: str) -> str | None:
    """None when trusted, else a short human-readable rejection reason."""
    try:
        real = os.path.realpath(p)
        if not os.path.isfile(real):
            return f"{real} does not exist"
        if os.name == "nt" or not hasattr(os, "geteuid"):
            return None
        euid = os.geteuid()

        def _admin_owned(uid: int) -> bool:
            # euid (ours) or root/admin (0): an interpreter either we or the
            # system controls. Hosted-CI caches (hostedtoolcache) and macOS
            # Homebrew are euid/admin-owned; /usr/bin is root-owned.
            return uid == euid or uid == 0

        st_file = os.stat(real)
        st_dir = os.stat(os.path.dirname(real))
        # The interpreter's BYTES must never be world-writable, and must be
        # admin-owned. Group-writable is accepted ONLY in the self-group case
        # (owner is us AND every account that writes through that group is us
        # or root): hosted-CI tool caches extract the interpreter 0775 under the
        # runner's own group. Being our primary group is not enough: another
        # member of it could swap the bytes.
        if st_file.st_mode & _stat.S_IWOTH:
            return f"{real} is world-writable"
        if st_file.st_mode & _stat.S_IWGRP and not (
            st_file.st_uid == euid and _group_writers_ok(st_file.st_gid, euid)
        ):
            return f"{real} is group-writable by a foreign group"
        if not _admin_owned(st_file.st_uid):
            return f"{real} is owned by uid {st_file.st_uid}, not by us or root"
        # The containing DIR must not be world-writable. Group-writable is the
        # admin-group case (hostedtoolcache 0775 under the runner's own group)
        # and is accepted only when root owns the dir, or when the owner is us
        # AND no one but us or root writes through that group -- a group-writable
        # dir whose group is any other account would let that account swap the
        # interpreter.
        if st_dir.st_mode & _stat.S_IWOTH:
            return f"{os.path.dirname(real)} is world-writable"
        if st_dir.st_mode & _stat.S_IWGRP and not (
            st_dir.st_uid == 0
            or (st_dir.st_uid == euid and _group_writers_ok(st_dir.st_gid, euid))
        ):
            return (f"{os.path.dirname(real)} is group-writable by a group "
                    f"the user does not control (uid {st_dir.st_uid}, "
                    f"gid {st_dir.st_gid})")
        return None
    except (OSError, ValueError) as exc:
        # ValueError: embedded null byte in path (realpath raises it, not
        # OSError). Without catching it, one bad candidate aborts the entire
        # resolver search instead of being rejected and skipped.
        return f"stat failed: {exc}"


@lru_cache(maxsize=64)
def _group_writers_ok(gid: int, euid: int) -> bool:
    """True when every account that can write through group `gid` is us or root:
    the group's listed members plus accounts whose primary group it is. An unknown
    group is trusted only when it is our own primary group (no one else is known).
    Root's group, and admin (80) on macOS, pass: their members can already become
    root, and Homebrew and python.org folders are admin-writable on every Mac."""
    if gid == 0 or (sys.platform == "darwin" and gid == 80):
        return True
    try:
        import grp  # noqa: PLC0415
        import pwd  # noqa: PLC0415
    except ImportError:
        return False
    try:
        me = pwd.getpwuid(euid).pw_name
    except KeyError:
        return False
    try:
        writers = set(grp.getgrgid(gid).gr_mem)
    except KeyError:
        writers = set() if gid == os.getegid() else {"?"}
    if not writers <= {me, "root"}:
        return False  # before getpwall(), which can walk a company directory
    writers |= {pw.pw_name for pw in pwd.getpwall() if pw.pw_gid == gid}
    return writers <= {me, "root"}


def _dir_reason(d: str, euid: int, child_uid: int | None = None) -> str | None:
    """Owner and write rules for a folder on the way to an interpreter. With child_uid
    (the next entry is a real folder, not the file or a link), a sticky world-writable
    folder such as /tmp is accepted when that entry is ours or root's: no one else can
    rename it."""
    st = os.stat(d)
    if st.st_uid not in (euid, 0):
        return f"{d} is owned by uid {st.st_uid}, not by us or root"
    if st.st_mode & _stat.S_IWOTH and not (st.st_mode & _stat.S_ISVTX and child_uid in (euid, 0)):
        return f"{d} is world-writable"
    if st.st_mode & _stat.S_IWGRP and not _group_writers_ok(st.st_gid, euid):
        return f"{d} is group-writable by a group with other members (gid {st.st_gid})"
    return None


def py_link_chain_reason(p: str) -> str | None:
    """None when the path AS EXECUTED is safe, else a reason.

    py_trust_reason checks the symlink's target, but exec() follows the path
    given. A venv's python is a symlink, and running its realpath would lose the
    venv, so callers run the unresolved path. Every folder exec() passes through,
    from the root down and through every symlink hop (file or folder), must pass
    the owner and write rules, and each link must be owned by us or root, or
    someone else could swap a component between this check and the exec. POSIX
    only (Windows: see py_trust_reason)."""
    if os.name == "nt" or not hasattr(os, "geteuid"):
        return None
    try:
        euid, hops = os.geteuid(), 0
        # Not abspath: it folds "link/.." by text, while exec() follows the
        # link first and takes ".." from where the link points.
        full = p if os.path.isabs(p) else os.path.join(os.getcwd(), p)
        cur, todo = os.sep, full.split(os.sep)[1:]
        while todo:
            name = todo.pop(0)
            if name in ("", "."):
                continue
            if name == "..":
                cur = os.path.dirname(cur)
                continue
            nxt = os.path.join(cur, name)
            st = os.lstat(nxt)
            why = _dir_reason(cur, euid, st.st_uid if _stat.S_ISDIR(st.st_mode) else None)
            if why:
                return f"{p}: {why}"
            if _stat.S_ISLNK(st.st_mode):
                hops += 1
                if hops > 40:
                    return f"{p}: too many symlink hops"
                if st.st_uid not in (euid, 0):
                    return f"symlink {nxt} is owned by uid {st.st_uid}, not by us or root"
                target = os.readlink(nxt)
                if os.path.isabs(target):
                    cur = os.sep
                todo[:0] = target.split(os.sep)
                continue
            if todo and not _stat.S_ISDIR(st.st_mode):
                return f"{p}: {nxt} is not a folder"
            cur = nxt
        return None
    except (OSError, ValueError) as exc:
        return f"stat failed: {exc}"


def py_exec_trust_reason(p: str) -> str | None:
    """py_trust_reason for the target plus py_link_chain_reason for the path that
    is executed. Use it wherever the unresolved path is run."""
    return py_trust_reason(p) or py_link_chain_reason(p)


def py_path_is_trusted(p: str) -> bool:
    """Trusted iff the interpreter's bytes are admin-owned (euid or root) and
    not group/other-writable, and its dir is not world-writable and not
    group-writable by a third party. On Windows, stat ownership is unreliable
    under Git-Bash, so require only that the path is a real file."""
    return py_trust_reason(p) is None
