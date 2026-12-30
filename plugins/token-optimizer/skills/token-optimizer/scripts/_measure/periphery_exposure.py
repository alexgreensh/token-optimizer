"""Build bounded periphery maps and return the paths actually included."""
from pathlib import Path
import hashlib
import io
import json
import os
import re
import time

from path_privacy import redact_for_cut, safe_path

# Redacting takes about a millisecond per KB and the read hook waits for it, so this
# is what ONE read may redact: all its related files and their maps together.
MAX_RELATED_BYTES = 400 * 1024


def _size(texts):
    return sum(len(t.encode("utf-8", "replace")) for t in texts)


def build(paths, limit, budget, summarize, shown_paths=None):
    """The user did not open these files: each is redacted whole before any
    line is picked (so a short line or a rule spanning omitted lines is still
    caught), and a file that cannot be redacted, or no longer fits, is skipped."""
    parts = []
    total = 0
    left = MAX_RELATED_BYTES

    def spend(size):
        nonlocal left
        if size > left:
            return False
        left -= size
        return True

    for raw in paths:
        if len(parts) >= limit or total >= budget:
            break
        path = Path(raw)
        try:
            if path.stat().st_size > left:
                continue
            with open(path, "rb") as fh:
                data = fh.read(left + 1)  # it may have grown since
            if not spend(len(data)):
                continue
            raw_text = io.TextIOWrapper(io.BytesIO(data), encoding="utf-8", errors="replace").read()
            safe = redact_for_cut(raw_text)
            if safe is None:
                continue
            result = summarize(path, content=safe)
            if safe != raw_text and not getattr(result, "eligible", True):
                result = _raw_map_if_clean(path, raw_text, safe, result, summarize, spend)
        except Exception:
            continue
        if not result.replacement_text:
            continue
        chunk = f"# periphery: {safe_path(path.name)} ({result.replacement_type})\n{result.replacement_text}"
        if total + len(chunk) > budget:
            break
        parts.append(chunk)
        total += len(chunk)
        if shown_paths is not None:
            shown_paths.append(str(raw))
    return "\n\n".join(parts)


_WINDOW = 6


_PLACEHOLDER = re.compile(r"\[CREDENTIAL REDACTED: [^\]]{1,256}\]")


def _nothing_to_hide(text, spend=None):
    """The redactor changes nothing in `text` but the label of a placeholder already
    there. A placeholder that itself changes holds a secret and does not pass, nor
    does a text too long for what `spend` has left."""
    held = set(_PLACEHOLDER.findall(text))
    if spend and not spend(_size([text, *held])):
        return False
    safe = redact_for_cut(text)
    if safe is None or any(redact_for_cut(p) != p for p in held):
        return False
    return safe == text or _PLACEHOLDER.sub("[]", safe) == _PLACEHOLDER.sub("[]", text)


def _raw_map_if_clean(path, raw_text, safe, fallback, summarize, spend=None):
    """A placeholder can break the parse of redacted source. The map of the raw
    source is kept only when it is a parsed map and holds, in any letter case, no
    6-character piece and no word of what the redactor changed on a line (two values
    on one line make one span, names between them included), and the redactor finds
    nothing to change in it; otherwise the redacted digest stands."""
    raw_lines, safe_lines = raw_text.splitlines(), safe.splitlines()
    if len(raw_lines) != len(safe_lines):
        return fallback
    removed = []
    for a, b in zip(raw_lines, safe_lines):
        if a == b:
            continue
        start = 0
        while start < min(len(a), len(b)) and a[start] == b[start]:
            start += 1
        end = 0
        while end < min(len(a), len(b)) - start and a[-1 - end] == b[-1 - end]:
            end += 1
        removed.append(a[start:len(a) - end])
    result = summarize(path, content=raw_text)
    text = (result.replacement_text or "").casefold()
    if not result.eligible or not _nothing_to_hide(result.replacement_text, spend):
        return fallback
    for piece in (r.casefold() for r in removed):
        words = re.findall(r"\w{3,}", piece) + re.findall(r"[^\s'\"`,;()\[\]{}=:]{3,}", piece)
        if any(word in text for word in words):
            return fallback
        if any(piece[i:i + _WINDOW] in text for i in range(max(1, len(piece) - _WINDOW + 1))):
            return fallback
    return result


def _hash(value):
    return hashlib.sha256(str(value).encode("utf-8", "replace")).hexdigest()


def exposure_rows(session_id, tool_id, shown, language, band):
    """Stable unique IDs for shown paths; no source paths or content persisted."""
    return _rows(session_id, tool_id, shown, language, band, "map")


def control_rows(session_id, tool_id, path, language, band):
    return _rows(session_id, tool_id, [path], language, band, "no_map")


def _rows(session_id, tool_id, shown, language, band, arm):
    if not session_id or not tool_id:
        return []
    rows, seen = [], set()
    for path in shown:
        identity = json.dumps([session_id, tool_id, str(path), arm], separators=(",", ":"))
        exposure_id = _hash(identity)
        if exposure_id in seen:
            continue
        seen.add(exposure_id)
        rows.append({"exposure_id": exposure_id, "session_id": _hash(session_id),
                     "tool_use_id": _hash(tool_id),
                     "path_id": _hash(json.dumps([session_id, str(path)], separators=(",", ":"))),
                     "language": language, "band": band, "timestamp": time.time(),
                     "arm": arm, "read_confirmed": False})
    return rows


def record_exposures(snapshot_dir, session_id, tool_id, shown, language, band):
    _record(snapshot_dir, exposure_rows(session_id, tool_id, shown, language, band))


def record_control(snapshot_dir, session_id, tool_id, path, language, band):
    _record(snapshot_dir, control_rows(session_id, tool_id, path, language, band))


def record_target_outline(snapshot_dir, session_id, tool_id, path, language, band):
    """Keep target substitutions distinct from periphery-map treatments."""
    rows = _rows(session_id, tool_id, [path], language, band, "legacy_skeleton")
    _record(snapshot_dir, rows)
    return rows


def _record(snapshot_dir, rows):
    if not rows:
        return
    directory = snapshot_dir / "diagnostics"
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    from .structure_funnel import make_room
    from hook_state_markers import after_cut_line
    make_room(directory / "periphery_exposures.jsonl")
    fd = os.open(str(directory / "periphery_exposures.jsonl"), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as fh:
        fh.write(after_cut_line(directory / "periphery_exposures.jsonl") + "".join(json.dumps(row, separators=(",", ":")) + "\n" for row in rows))
