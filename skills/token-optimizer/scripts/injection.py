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


class _LostWrite(OSError):
    """The rename succeeded but a competing writer replaced the file."""


def _write_atomic(filepath, content, original):
    """Neither follow a substituted symlink nor overwrite an outside edit."""
    from codex_io import atomic_write
    mode = stat.S_IMODE(filepath.lstat().st_mode) if original is not None else 0o600
    if not mode & 0o222:
        raise PermissionError("read-only instruction file")
    atomic_write(filepath, content, mode=mode, replace_symlink=True, durable=False,
                 before_replace=lambda: filepath.parent.resolve() == filepath.parent and _read(filepath) == original)
    if _read(filepath) != content:
        raise _LostWrite("instruction file write could not be verified")


def _lease(path):
    from hook_runtime import lease_lock
    # This lock only coordinates live processes. No crash durability needed.
    return lease_lock(path.with_name(f".{path.name}.token-optimizer.lease"),
                      acquire_timeout=0, reclaim_released=True, durable=False)


_MARKER_OPEN = "<!-- TOKEN_OPTIMIZER:{section} -->"
_MARKER_CLOSE = "<!-- /TOKEN_OPTIMIZER:{section} -->"
_ROUTING = "MODEL_ROUTING"
# Pre-version writers replace their first marker pair or append when absent.
# An empty pair shields the advice when the legacy writer reads this format.
# A rename based on an earlier read needs the independent recovery copy below.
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


def _without_reinsertion(text, section):
    """A legacy uninstall can remove the inner pair, then append a new one.

    Remove only a complete, separately stamped legacy pair after the wrapper.
    Never consume the user text between the two blocks.
    """
    if section != _ROUTING or _END not in text:
        return text
    opening = _MARKER_OPEN.format(section=section)
    closing = _MARKER_CLOSE.format(section=section)
    start = text.find(opening, text.index(_END) + len(_END))
    if start < 0:
        return text
    if text.count(opening) != 1 or text.count(closing) != 1:
        raise ValueError("ambiguous legacy routing markers")
    legacy = _find(text[start:], section)
    if not legacy or not legacy.stamp or "date" not in legacy.stamp or legacy.stamp["version"]:
        raise ValueError("unexpected legacy routing block")
    return text[:start] + text[start + legacy.end:]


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


def _policy(path):
    """Read the maximum writer and its advice, including old version-only files."""
    sidecar = path.with_name(f".{path.name}.token-optimizer.routing-version")
    raw = _read(sidecar)
    label, _, payload = (raw or "").partition("\n")
    version = _version(label)
    if raw is not None and not any(version):
        raise ValueError("unrecognized routing version")
    saved = _find(payload, _ROUTING) if payload else None
    if payload and (not saved or saved.start or saved.end != len(payload)
                    or saved.legacy_edit or _previous(saved) != version):
        raise ValueError("invalid routing recovery copy")
    return version, saved


def _save_policy(path, version, payload=""):
    """Only the managed block belongs here. Never copy surrounding user notes."""
    from codex_io import atomic_write
    sidecar = path.with_name(f".{path.name}.token-optimizer.routing-version")
    raw = _read(sidecar)
    value = version + ("\n" + payload if payload else "")
    if raw == value:
        return
    atomic_write(sidecar, value, replace_symlink=True, durable=False,
                 before_replace=lambda: _read(sidecar) == raw)
    if _read(sidecar) != value:
        raise OSError("routing policy was not saved")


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
        text = _without_reinsertion(original or "", section)
        existing = _find(text, section)
        stamp, advice, writer = timestamp, content, version
        keep_bytes = False
        if routing:
            previous = _previous(existing)
            if previous is None or (existing and not any(current)):
                return unchanged, None, None
            floor, saved = _policy(path)
            if previous > max(current, floor):
                return unchanged, None, None
            if current < floor:
                if not saved:
                    return dict(unchanged, absent=not existing), None, None
                # An old process may have replaced the entire file after our
                # last commit. Recover the winner, even from a lower writer.
                advice, writer, stamp = saved.body, saved.stamp["version"], saved.stamp.get("date")
            if existing and existing.body == advice:
                unwrapped = not text.startswith(_START, existing.start)
                keep_bytes = not existing.legacy_edit and not (unwrapped and any(previous))
                if keep_bytes and floor >= current and saved and saved.body == advice:
                    return unchanged, None, None
                stamp = existing.stamp.get("date")
        if not routing:
            # Byte-stability for prompt cache: identical non-routing advice with
            # no explicit timestamp override must never churn CLAUDE.md bytes.
            if existing and existing.body == advice and stamp is None and not existing.legacy_edit:
                return unchanged, None, None
            stamp = stamp or datetime.now().strftime("%Y-%m-%dT%H:%M")
        label = f"updated {stamp}" if stamp else "routing"
        if routing and any(_version(writer)):
            block = f"{_START}{opening}{closing}\n{advice}\n<!-- {label} v{writer} -->{_END}"
        else:
            block = f"{opening}\n{advice}\n<!-- {label} -->\n{closing}"
        policy = (writer, block) if routing and any(_version(writer)) else None
        if keep_bytes:
            return unchanged, None, policy
        eol = "\r\n" if "\r\n" in text else "\n"
        block = block.replace("\n", eol)
        if existing:
            old = text[existing.start:existing.end]
            if old == block:
                return unchanged, None, None
            trailing = text[existing.end:]
            if not routing and trailing.strip():
                # Move updated volatile block to the tail so stable user rules stay cached.
                before = text[:existing.start].rstrip("\r\n")
                after = trailing.lstrip("\r\n")
                combined = (before + 2 * eol + after) if (before and after) else (before or after)
                new = combined.rstrip("\r\n") + 2 * eol + block + eol
            else:
                new = text[:existing.start] + block + trailing
            action, diff = "replaced", f"--- {old}\n+++ {block}"
        else:
            prefix = text.rstrip("\r\n") + 2 * eol if text else ""
            new = prefix + block + eol
            action, diff = "inserted", f"+++ {block}"
        return {"action": action, "diff": diff, "filepath": str(filepath)}, new, policy

    result, new, policy = plan(_read(path))
    if dry_run or (new is None and not policy):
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
        result, new, policy = plan(latest)
        if new is not None:
            try:
                _write_atomic(path, new, latest)
            except _LostWrite:
                # d135c79e could already have staged its unconditional rename.
                # Retry once, preserving all current user text. An unrecognized
                # edit is never a reason to overwrite the editor's version.
                raced = _read(path)
                legacy = _find(raced or "", section)
                if (not policy or not legacy or not legacy.stamp or legacy.stamp["version"]
                        or "date" not in legacy.stamp or (allowed and not allowed())):
                    raise
                _save_policy(path, *policy)
                result, new, policy = plan(raced)
                if new is None:
                    raise
                _write_atomic(path, new, raced)
        if policy:
            _save_policy(path, *policy)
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
    text = _without_reinsertion(_read(Path(filepath)) or "", section)
    return _age(_find(text, section), max_age_hours)


def remove_managed_block(filepath, section, dry_run=False, *, stale_only=False, writer_version=None,
                         on_complete=None):
    """Check the current block under the writer lease before expiring it."""
    path = Path(filepath)
    result = {"action": "not_found", "filepath": str(path)}

    def remove(original, commit):
        text = _without_reinsertion(original or "", section)
        block = _find(text, section)
        if not block:
            return result
        if stale_only:
            age = _age(block, DEFAULT_MAX_AGE_HOURS)
            if not age["stale"]:
                return dict(result, action="unchanged")
            if section == _ROUTING:
                version = _writer(writer_version)
                previous = _previous(block)
                floor, saved = _policy(path)
                if (previous is None or not any(_version(version))
                        or _version(version) < max(previous, floor)
                        or (saved and saved.body != block.body and previous < floor)):
                    return dict(result, action="unchanged")
        if commit:
            before, after = text[:block.start], text[block.end:]
            if before.endswith("\r\n\r\n"):
                before = before[:-2]
            elif before.endswith("\n\n"):
                before = before[:-1]
            eol = "\r\n" if after.startswith("\r\n") else "\n"
            _write_atomic(path, before + after.removeprefix(eol), original)
            if section == _ROUTING:
                if stale_only:
                    _save_policy(path, version)
                else:
                    path.with_name(f".{path.name}.token-optimizer.routing-version").unlink(missing_ok=True)
        return dict(result, action="removed")

    path = path.parent.resolve() / path.name
    original = _read(path)
    if dry_run or (on_complete is None and not _find(_without_reinsertion(original or "", section), section)):
        return remove(original, False)
    with _lease(path) as acquired:
        if not acquired:
            raise BlockingIOError("instruction file busy")
        outcome = remove(_read(path), True)
        if on_complete is not None:
            on_complete()
        return outcome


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
