#!/usr/bin/env python3
"""Pick the Python that hermes-doctor's hook-dispatch probe runs, and parse what it prints.

Split out of hermes_doctor.py. The probe runs an interpreter, so the choice is a
trust decision:

- TOKEN_OPTIMIZER_HERMES_PYTHON, when set, is the only candidate (no fallback).
- Else the python next to the `hermes` launcher, or the one its shebang names
  (`#!/usr/bin/env python3` included), then sys.executable.
- Lookups use an explicit search path with no empty, relative or current-folder
  entries. Windows shutil.which() still puts the current folder first, even with
  path= (always on 3.9-3.11; on 3.12+ unless NoDefaultCurrentDirectoryInExePath
  is set), so a candidate that sits in the current folder, or anywhere in a git
  checkout containing it, is refused too. Only the explicit override may live
  there.
- sys.executable is exempt from that folder rule on purpose: it is the
  interpreter already running this doctor, so running it again executes nothing
  the user has not already run. It must still pass the trust gate.
- Every candidate passes py_trust.py_exec_trust_reason: the target's owner and
  write rules, and on POSIX the folder of the path that is run and of every
  symlink hop. The unresolved path is run, so a venv keeps its packages.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
from pathlib import Path


def _is_windows() -> bool:
    return os.name == "nt"


def _real(p: str) -> str:
    return os.path.normcase(os.path.realpath(p))


def _within(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip("\\/") + os.sep)


def checkout_roots(cwd: str | None = None) -> tuple[str, str | None]:
    """(current folder, top of the git checkout containing it or None), both real paths."""
    here = _real(cwd or os.getcwd())
    probe = here
    while True:
        if os.path.lexists(os.path.join(probe, ".git")):
            return here, probe
        parent = os.path.dirname(probe)
        if parent == probe:
            return here, None
        probe = parent


def untrusted_location(candidate: str, roots: tuple[str, str | None]) -> str | None:
    """A reason when the candidate (as given or resolved) is in the current folder or its checkout."""
    here, top = roots
    for form in {os.path.normcase(os.path.abspath(candidate)), _real(candidate)}:
        if os.path.dirname(form) == here:
            return f"{candidate} is in the current folder"
        if top and _within(form, top):
            return f"{candidate} is inside the git checkout {top} that holds the current folder"
    return None


def safe_search_path(path_env: str | None = None, roots: tuple[str, str | None] | None = None) -> str:
    """PATH without empty, relative, current-folder or checkout entries."""
    roots = roots or checkout_roots()
    here, top = roots
    keep: list[str] = []
    raw = os.environ.get("PATH", os.defpath) if path_env is None else path_env
    for entry in raw.split(os.pathsep):
        entry = entry.strip().strip('"') if _is_windows() else entry
        if not entry or not os.path.isabs(entry):
            continue
        if _is_windows() and not os.path.splitdrive(entry)[0]:
            continue  # "\\bin" is drive-relative: it moves with the current drive
        real = _real(entry)
        if real == here or (top and _within(real, top)):
            continue
        keep.append(entry)
    return os.pathsep.join(keep)


def _which(name: str, search: str, roots: tuple[str, str | None]) -> str | None:
    found = shutil.which(name, path=search) if search else None
    if found and untrusted_location(found, roots) is None:
        return found
    return None


def hermes_python() -> tuple[str | None, str]:
    """(interpreter, note) for the probe; None when no candidate is trusted."""
    from py_trust import py_exec_trust_reason  # noqa: PLC0415

    def _first_trusted(cands: list[str], refused: list[str]) -> tuple[str | None, str]:
        reasons = refused + [f"{c}: {r}" for c in cands for r in [py_exec_trust_reason(c)] if r]
        ok = [c for c in cands if py_exec_trust_reason(c) is None]
        if ok:
            return ok[0], (f"skipped {'; '.join(refused)}, so the probe used {ok[0]}" if refused else "")
        return None, f"refused untrusted interpreter ({'; '.join(reasons) or 'none found'})"

    override = os.environ.get("TOKEN_OPTIMIZER_HERMES_PYTHON", "").strip()
    if override:
        return _first_trusted([override], [])
    roots = checkout_roots()
    search = safe_search_path(roots=roots)
    cands: list[str] = []
    refused: list[str] = []
    launcher = _which("hermes", search, roots)
    if launcher:
        bindir = Path(launcher).resolve().parent  # pipx links the launcher
        for name in ("python.exe", "python3", "python"):
            if (bindir / name).is_file():
                why = untrusted_location(str(bindir / name), roots)
                (refused.append(why) if why else cands.append(str(bindir / name)))
        try:
            first = Path(launcher).read_text(encoding="utf-8", errors="ignore").splitlines()[0]
        except (OSError, IndexError):
            first = ""
        words = first[2:].split() if first.startswith("#!") else []
        if words and Path(words[0]).name == "env":  # also `env -S` and `env VAR=value`
            words = [w for w in words[1:] if not w.startswith("-") and "=" not in w][:1]
            words = [_which(words[0], search, roots) or ""] if words else []
        target = words[0] if words else ""
        if target and untrusted_location(target, roots):
            refused.append(str(untrusted_location(target, roots)))
        elif target and Path(target).name.lower().startswith("python") and Path(target).is_file():
            cands.append(target)
        elif words and not cands:
            picked, why = _first_trusted([sys.executable] if sys.executable else [], refused)
            return picked, why or (f"could not resolve the `hermes` launcher's shebang ({first[2:].strip()[:80]}) "
                                   f"to a Python safely, so the probe used {picked}")
    return _first_trusted(cands + ([sys.executable] if sys.executable else []), refused)


def version_tuple(text: str) -> tuple[int, ...]:
    found = re.match(r"\s*(\d+(?:\.\d+)*)", str(text))
    return tuple(int(x) for x in found.group(1).split(".")) if found else ()


def outside_requires_python(version: str, spec) -> bool:
    """True only when `version` clearly violates a simple Requires-Python spec
    (>=, >, <=, <, ==, != on plain releases, and ==X.Y.* prefix equality). Release
    tuples are zero-padded, so 3.11.0 equals 3.11. Anything else reads as inside
    (undecided, fail-open)."""
    have = version_tuple(version)
    for clause in (spec.split(",") if have and isinstance(spec, str) else []):
        clause = clause.strip()
        op = next((o for o in (">=", "<=", "==", "!=", ">", "<") if clause.startswith(o)), None)
        rest = clause[len(op):].strip() if op and not clause.startswith("===") else ""
        wild = op == "==" and rest.endswith(".*")
        if not re.fullmatch(r"\d+(?:\.\d+)*", rest[:-2] if wild else rest):
            continue  # ~=, ===, !=X.*, pre-releases, local versions: undecided
        want = version_tuple(rest)
        size = len(want) if wild else max(len(have), len(want))
        a = (have + (0,) * size)[:size]
        b = want + (0,) * (size - len(want))
        if not {">=": a >= b, "<=": a <= b, ">": a > b, "<": a < b, "==": a == b, "!=": a != b}[op]:
            return True
    return False


def last_json_line(text: str) -> dict | None:
    for line in reversed((text or "").strip().splitlines()):
        try:
            data = json.loads(line)
        except ValueError:
            continue
        if isinstance(data, dict):
            return data
    return None
