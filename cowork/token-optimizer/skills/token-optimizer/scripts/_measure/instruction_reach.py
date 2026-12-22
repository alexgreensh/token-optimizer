"""Which instruction text can name a skill or server, and since when a file is really here.

Skill settings and skill folders are global, so before anything global is cut
the text of EVERY project this profile has worked in must be searched, not only
the folder the current process happens to run in.

Python 3.9+ stdlib only. Never called from a blocking hook.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re

from .structural_ledger import encode_project

MAX_TEXT_BYTES = 512 * 1024
_HEAD_BYTES = 256 * 1024
_IMPORT_RE = re.compile(r"(?:^|\s)@([^\s`'\"<>()]+)")
_MEMORY_NAMES = ("CLAUDE.md", "CLAUDE.local.md", ".claude/CLAUDE.md")
_TEXT_DIRS = ("rules", "commands", "agents", "skills", "hooks")
_TEXT_EXTS = frozenset({".md", ".sh", ".py", ".js", ".json"})


def changed_at(st):
    """Latest moment this file can have arrived or changed here.

    cp -p, unzip, tar and rsync -a restore the old modification date. The
    inode change time cannot be set by a program, so it dates the copy.
    """
    return max(st.st_mtime, st.st_ctime)


def _transcript_cwd(folder):
    """Working folder recorded in the newest transcript of one project folder."""
    newest = None
    with os.scandir(folder) as entries:
        for entry in entries:
            if entry.name.endswith(".jsonl") and entry.is_file(follow_symlinks=False):
                when = entry.stat(follow_symlinks=False).st_mtime
                if newest is None or when > newest[0]:
                    newest = (when, entry.path)
    if newest is None:
        return None
    first, left = None, _HEAD_BYTES
    with open(newest[1], "rb") as stream:
        while left > 0:
            raw = stream.readline(left)
            if not raw:
                break
            left -= len(raw)
            if b'"cwd"' not in raw:
                continue
            try:
                cwd = json.loads(raw).get("cwd")
            except (ValueError, AttributeError):
                continue
            if not isinstance(cwd, str) or not os.path.isabs(cwd):
                continue
            if encode_project(cwd) == os.path.basename(str(folder)):
                return cwd
            first = first or cwd
    return first


def known_projects(facade, *, strict=False):
    """Every existing project folder this profile has a record of."""
    found = {}
    home = getattr(facade, "HOME", None)
    if home is not None:
        try:
            listed = json.loads((Path(home) / ".claude.json").read_text(encoding="utf-8")).get("projects")
        except FileNotFoundError:
            listed = None
        except (OSError, ValueError, AttributeError):
            listed = None  # the transcripts below name the same folders
        for path in listed if isinstance(listed, dict) else ():
            if os.path.isabs(path):
                found[encode_project(path)] = path
    root = Path(facade.CLAUDE_DIR) / "projects"
    if root.is_dir():
        for folder in root.iterdir():
            if folder.name in found:
                continue
            try:
                cwd = _transcript_cwd(folder) if folder.is_dir() else None
            except OSError:
                if strict:
                    raise
                continue
            if cwd:
                found[folder.name] = cwd
    return sorted({Path(p) for p in found.values() if os.path.isdir(p)})


def _project_files(project, skip):
    """Instruction files Claude can load when it works in ``project``."""
    for folder in (project, *list(project.parents)[:3]):
        if folder in skip or folder.resolve() in skip:
            continue
        for name in _MEMORY_NAMES:
            yield folder / name
    base = project / ".claude"
    if project in skip or project.resolve() in skip or not base.is_dir():
        return
    yield base / "settings.json"
    yield base / "settings.local.json"
    for sub in _TEXT_DIRS:
        folder = base / sub
        if folder.is_dir():
            for path in folder.rglob("*"):
                if path.suffix.lower() in _TEXT_EXTS:
                    yield path


def imported_text(path, text, seen, depth=5):
    """Text of the files a CLAUDE.md pulls in with @path, followed like Claude does."""
    out = []
    for match in _IMPORT_RE.finditer(text) if depth else ():
        ref = Path(os.path.expanduser(match.group(1)))
        target = ref if ref.is_absolute() else path.parent / ref
        try:
            real = target.resolve()
            if real in seen or not real.is_file() or real.stat().st_size > MAX_TEXT_BYTES:
                continue
            seen.add(real)
            body = real.read_text(encoding="utf-8", errors="replace")
        except (OSError, RuntimeError, ValueError):
            continue
        out.append(body)
        out.extend(imported_text(real, body, seen, depth - 1))
    return out


def other_project_text(facade, *, strict=False, skip=()):
    """Distinct instruction texts from every known project.

    ``strict`` raises when a file that exists cannot be read: a caller that
    acts by itself must not take "could not look" for "nobody names it".
    """
    texts, paths, hashes = [], set(), set()
    skip = {q for p in skip for q in (Path(p), Path(p).resolve())}
    for project in known_projects(facade, strict=strict):
        try:
            for path in _project_files(project, skip):
                if not path.is_file():
                    continue
                real = path.resolve()
                if real in paths:
                    continue
                paths.add(real)
                if real.stat().st_size > MAX_TEXT_BYTES:
                    continue
                text = real.read_text(encoding="utf-8", errors="replace")
                digest = hashlib.sha256(text.encode("utf-8", "replace")).digest()
                if digest in hashes:
                    continue  # worktrees of one repository carry the same files
                hashes.add(digest)
                texts.append(text)
                if path.name.startswith("CLAUDE"):
                    texts.extend(imported_text(real, text, paths))
        except OSError:
            if strict:
                raise
    return texts
