"""Checked insertion and removal of managed instruction blocks."""

import os
import re
import stat
import sys
from collections import namedtuple
from datetime import datetime
from pathlib import Path


def _read(filepath):
    """Refuse links, devices and pipes even when the destination does not exist."""
    try:
        if not stat.S_ISREG(filepath.lstat().st_mode):
            raise ValueError("expected a regular instruction file")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        with os.fdopen(os.open(filepath, flags), "rb") as stream:
            return stream.read().decode("utf-8")
    except FileNotFoundError:
        return None


def _write_atomic(filepath, content, original):
    """Neither follow a substituted symlink nor overwrite an outside edit."""
    from codex_io import atomic_write
    mode = stat.S_IMODE(filepath.lstat().st_mode) if original is not None else 0o600
    if not mode & 0o222:
        raise PermissionError("read-only instruction file")
    atomic_write(filepath, content, mode=mode, replace_symlink=True,
                 before_replace=lambda: _read(filepath) == original)
    if _read(filepath) != content:
        raise OSError("instruction file write could not be verified")


def _lease(path):
    from hook_runtime import lease_lock
    # This lock only coordinates live processes. No crash durability needed.
    return lease_lock(path.with_name(f".{path.name}.token-optimizer.lease"),
                      acquire_timeout=0, reclaim_released=True, durable=False)


_MARKER_OPEN = "<!-- TOKEN_OPTIMIZER:{section} -->"
_MARKER_CLOSE = "<!-- /TOKEN_OPTIMIZER:{section} -->"
_ROUTING = "MODEL_ROUTING"
# Pre-version writers replace their first marker pair or append when absent.
# Give them an empty pair BEFORE the authoritative instructions. Even repeated
# legacy writes cannot consume the new advice, its stamp, or adjacent notes.
_START = "<!--TO:R-->"
_END = "<!--/TO:R-->"
_STAMP = re.compile(r"<!-- updated (?P<date>\d{4}-\d\d-\d\dT\d\d:\d\d)(?: v(?P<version>\S+))? -->")
_ROUTING_STAMP = re.compile(r"<!-- routing(?: v(?P<version>\S+))? -->")
_Block = namedtuple("_Block", "start end body stamp legacy_edit")
DEFAULT_MAX_AGE_HOURS = 48


def _version(value):
    if isinstance(value, str) and re.fullmatch(r"\d+\.\d+\.\d+", value):
        return tuple(map(int, value.split(".")))
    return (0, 0, 0)


def _writer(explicit):
    return explicit or getattr(sys.modules.get("measure"), "TOKEN_OPTIMIZER_VERSION", "0.0.0")


def _routing_text(body):
    header = "## Model & Effort Routing (by Token Optimizer)\n"
    if body.startswith(header):
        body = "## Model & Effort Routing\n" + body[len(header):]
        body = body.replace("\n- For a specific task, run: ", "\n- ")
        body = body.replace("For each task pick both a model and an effort level. Effort maps to this platform's ",
                            "Override earlier routing. Pick a model per task. Set effort via ")
    return body


def _find(text, section):
    opening = _MARKER_OPEN.format(section=section)
    closing = _MARKER_CLOSE.format(section=section)
    routing = section == _ROUTING
    wrapped = routing and (_START in text or _END in text)
    if routing:
        for left, right in ((opening, closing), (_START, _END)):
            if text.count(left) != text.count(right) or text.count(left) > 1:
                raise ValueError("ambiguous routing markers")
    start = text.find(_START if wrapped else opening)
    if start < 0:
        return None
    body_start = start + len(_START if wrapped else opening)
    end = text.find(_END if wrapped else closing, body_start)
    if end < 0:
        raise ValueError("incomplete managed block")
    legacy_edit = False
    if wrapped:
        # A legacy uninstaller can also remove its own pair.
        if text.startswith(opening, body_start):
            stop = text.find(closing, body_start)
            if not body_start < stop < end:
                raise ValueError("ambiguous legacy routing markers")
            legacy_edit = stop != body_start + len(opening)
            body_start = stop + len(closing)
        elif opening in text:
            raise ValueError("unexpected legacy routing block")
        else:
            legacy_edit = True
    body, _, stamp = text[body_start:end].replace("\r\n", "\n").strip("\n").rpartition("\n")
    parsed = _STAMP.fullmatch(stamp) or (routing and _ROUTING_STAMP.fullmatch(stamp))
    parsed = parsed.groupdict() if parsed else None
    return _Block(start, end + len(_END if wrapped else closing), body, parsed, legacy_edit)


def _previous(block):
    """Unknown stamps may belong to a newer format. Fail closed."""
    if not block:
        return (0, 0, 0)
    if not block.stamp:
        return None
    value = block.stamp["version"]
    return None if value and not any(_version(value)) else _version(value)


def _floor(path, advance=None):
    """Keep the maximum writer outside the prompt when no text edit is needed."""
    sidecar = path.with_name(f".{path.name}.token-optimizer.routing-version")
    raw = _read(sidecar)
    version = _version(raw)
    if raw is not None and not any(version):
        raise ValueError("unrecognized routing version")
    if advance and _version(advance) > version:
        from codex_io import atomic_write
        atomic_write(sidecar, advance, replace_symlink=True, before_replace=lambda: _read(sidecar) == raw)
        if _read(sidecar) != advance:
            raise OSError("routing version was not saved")
    return version


def inject_managed_block(filepath, section, content, dry_run=False, timestamp=None, *,
                         writer_version=None, defer=False, allowed=None):
    """Plan once on the hook. Only synchronous callers take the write lease."""
    path = Path(filepath)
    if not defer:
        path = path.parent.resolve() / path.name
    routing = section == _ROUTING
    opening = _MARKER_OPEN.format(section=section)
    closing = _MARKER_CLOSE.format(section=section)
    version = _writer(writer_version)
    current = _version(version)
    if routing:
        content = _routing_text(content)
        # Compact routing policies are timeless, even with a legacy caller
        # supplying a date. Explicitly dated older advice still supports TTL.
        if content.startswith("## Model & Effort Routing ("):
            timestamp = None
    unchanged = {"action": "unchanged", "diff": "", "filepath": str(filepath)}

    def plan(original):
        text = original or ""
        existing = _find(text, section)
        stamp = timestamp
        if routing:
            previous = _previous(existing)
            if previous is None or previous > current or (existing and not any(current)):
                return unchanged, None, False
            same = existing and existing.body == content
            if same and not existing.legacy_edit:
                # Identical installed versions only read the instruction file.
                advance = current > previous and current > _floor(path)
                return unchanged, None, advance
            if current < _floor(path):
                return dict(unchanged, absent=not existing), None, False
            if same:
                stamp = existing.stamp.get("date")
        if not routing:
            stamp = stamp or datetime.now().strftime("%Y-%m-%dT%H:%M")
        label = f"updated {stamp}" if stamp else "routing"
        if routing and any(current):
            block = f"{_START}{opening}{closing}\n{content}\n<!-- {label} v{version} -->{_END}"
        else:
            block = f"{opening}\n{content}\n<!-- {label} -->\n{closing}"
        eol = "\r\n" if "\r\n" in text else "\n"
        block = block.replace("\n", eol)
        if existing:
            old = text[existing.start:existing.end]
            if old == block:
                return unchanged, None, False
            new = text[:existing.start] + block + text[existing.end:]
            action, diff = "replaced", f"--- {old}\n+++ {block}"
        else:
            prefix = text.rstrip("\r\n") + 2 * eol if text else ""
            new = prefix + block + eol
            action, diff = "inserted", f"+++ {block}"
        return {"action": action, "diff": diff, "filepath": str(filepath)}, new, False

    result, new, advance = plan(_read(path))
    if dry_run or (new is None and not advance):
        return result
    if defer:
        return dict(unchanged, action="deferred")
    with _lease(path) as acquired:
        if not acquired:
            raise BlockingIOError("instruction file busy")
        if allowed is not None and not allowed():
            return dict(unchanged, action="cancelled")
        # The version may have advanced even if the prompt bytes didn't.
        latest = _read(path)
        result, new, advance = plan(latest)
        if advance:
            _floor(path, version)
        if new is not None:
            _write_atomic(path, new, latest)
        return result


def _age(block, max_age_hours):
    if not block:
        return {"stale": False, "age_hours": None, "exists": False}
    if block.stamp:
        if "date" not in block.stamp:
            return {"stale": False, "age_hours": None, "exists": True}
        try:
            then = datetime.fromisoformat(block.stamp["date"])
            hours = (datetime.now() - then).total_seconds() / 3600
            return {"stale": hours > max_age_hours, "age_hours": round(hours, 1), "exists": True}
        except ValueError:
            pass
    return {"stale": True, "age_hours": None, "exists": True}


def check_staleness(filepath, section, max_age_hours=DEFAULT_MAX_AGE_HOURS):
    return _age(_find(_read(Path(filepath)) or "", section), max_age_hours)


def remove_managed_block(filepath, section, dry_run=False, *, stale_only=False, writer_version=None):
    """Check the current block under the writer lease before expiring it."""
    path = Path(filepath)
    result = {"action": "not_found", "filepath": str(path)}

    def remove(original, commit):
        block = _find(original or "", section)
        if not block:
            return result
        if stale_only:
            age = _age(block, DEFAULT_MAX_AGE_HOURS)
            if not age["stale"]:
                return dict(result, action="unchanged")
            if section == _ROUTING:
                version = _writer(writer_version)
                previous = _previous(block)
                if (previous is None or not any(_version(version))
                        or _version(version) < max(previous, _floor(path))):
                    return dict(result, action="unchanged")
                if commit:
                    _floor(path, version)
        if commit:
            before, after = original[:block.start], original[block.end:]
            if before.endswith("\r\n\r\n"):
                before = before[:-2]
            elif before.endswith("\n\n"):
                before = before[:-1]
            eol = "\r\n" if after.startswith("\r\n") else "\n"
            _write_atomic(path, before + after.removeprefix(eol), original)
        return dict(result, action="removed")

    path = path.parent.resolve() / path.name
    original = _read(path)
    if dry_run or not _find(original or "", section):
        return remove(original, False)
    with _lease(path) as acquired:
        if not acquired:
            raise BlockingIOError("instruction file busy")
        return remove(_read(path), True)


def expire_stale(candidates, section, version):
    for path in candidates:
        try:
            state = check_staleness(path, section)
            if not state["stale"]:
                continue
            result = remove_managed_block(path, section, stale_only=True, writer_version=version)
            if result["action"] == "removed":
                print(f"[Token Optimizer] Removed stale {section} block from {path.name} "
                      f"(TTL: {DEFAULT_MAX_AGE_HOURS}h)", file=sys.stderr)
        except (OSError, ValueError):
            continue
