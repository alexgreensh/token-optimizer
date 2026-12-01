"""File paths on their way OUT of a lookup key: stored for display, shown, or injected.

Key columns (file_reads, cached_content, hint_serves, ...) keep the raw path, or
a re-read would stop matching. Every redaction here is credential_patterns'.
"""
import json
import re
import sys
import time
from pathlib import Path

WITHHELD = "[path withheld]"


def redacted(text):
    """Redacted copy, or None when the redactor is missing or refuses."""
    try:
        from credential_patterns import redact_credentials
        return redact_credentials(str(text))
    except Exception:
        return None


def safe_path(text):
    """Redacted copy for display; never the raw text."""
    safe = redacted(text)
    return WITHHELD if safe is None else safe


_TRACED = set()


def _trace(exc):
    """One stderr line per failing place: what failed and where, never the text."""
    tb = exc.__traceback__
    while tb is not None and tb.tb_next is not None:
        tb = tb.tb_next
    where = f"{Path(tb.tb_frame.f_code.co_filename).name}:{tb.tb_lineno}" if tb else "unknown"
    if where not in _TRACED:
        _TRACED.add(where)
        try:
            sys.stderr.write(f"[Token Optimizer] text withheld: {type(exc).__name__} at {where}\n")
        except Exception:
            pass


def _common(a, b):
    """Length of the common prefix, by halving (slice compares run in C)."""
    low, high = 0, min(len(a), len(b))
    while low < high:
        mid = (low + high + 1) // 2
        if a[low:mid] == b[low:mid]:
            low = mid
        else:
            high = mid - 1
    return low


def redact_for_cut(text, limit=None, margin=6000, redact=None, strict=False):
    """Redacted text for a caller that keeps the first `limit` characters, or None.

    Redaction shrinks text, so a secret cut at the edge of a bounded input could
    move into the kept part. The input therefore ends where no secret value can
    cross: at a line end. A PEM block may cross one, but a cut block is redacted
    to the end; user patterns may too, so they see the whole text. With no line
    end in reach, only redacted text that does not depend on what follows is kept:
    the part that is the same with either quote closed at the edge, back to the
    last space. limit None means no cut: the whole text, redacted. A failure gives
    None and one trace line; strict raises it instead.
    """
    try:
        import credential_patterns as cp
        redact = redact or cp.redact_credentials
        edge = None if limit is None else max(0, limit) + margin
        if edge is None or len(text) <= edge:
            return redact(text)
        custom = cp.get_custom_patterns()
        if custom:
            text = cp._redact_custom(text, custom)
        end = text.find("\n", edge, edge + margin)
        if end != -1 or len(text) <= edge + margin:
            return redact(text if end == -1 else text[:end])
        window = text[:edge + margin]
        safe = redact(window)
        for close in ('"', "'"):
            safe = safe[:_common(safe, redact(window + close))]
        return safe[:max(safe.rfind(space) for space in " \t\n") + 1]
    except Exception as exc:
        if strict:
            raise
        _trace(exc)
        return None


ARCHIVE_CAP = 5_242_880
ARCHIVE_CEILING = ARCHIVE_CAP + 262_144  # archive_result._STDIN_MAX_BYTES


def keeps_content(safe):
    """The part an archive keeps of `safe` holds something: not only padding, nor, when
    it is cut, only the label archive_result puts before a stream."""
    kept = safe[:ARCHIVE_CAP].strip()
    return bool(kept) and (len(safe) <= ARCHIVE_CAP or kept not in ("stdout:", "stderr:", "error:"))


def _bounded(text):
    """What redact_for_archive will redact of `text`; None when it will refuse it."""
    import credential_patterns as cp
    custom = bool(cp.get_custom_patterns())
    if len(text) > ARCHIVE_CEILING:
        end = -1 if custom else text.rfind("\n", ARCHIVE_CAP, ARCHIVE_CEILING)
        if end == -1:
            return None
        text = text[:end]
    # Built-in patterns never shorten padding, so nothing can move in before the cut.
    return text if custom or keeps_content(text) else None


def redact_for_archive(text, redact):
    """Redacted text for an archive that keeps ARCHIVE_CAP characters; raises when there
    is none to keep. Up to ARCHIVE_CEILING the whole text is redacted. A longer one is cut
    at its last line end in reach first, where no secret value can cross (a cut PEM block
    is redacted to the end). With no line end there, or with user patterns, which may
    cross one, it is refused: redacting all of it would stall the flush worker."""
    text = _bounded(text)
    if text is None:
        raise ValueError("too long to redact, or nothing to keep")
    safe = redact(text)
    if not keeps_content(safe):
        raise ValueError("nothing left to keep")
    return safe


BEFORE_CHECKPOINT = 512 * 1024  # what may be redacted before a checkpoint is written
BACKFILL_SECONDS = 2.0
_clock = time.monotonic


def source_of(item, key):
    """Which transcript record an archive entry was made from, kept in its manifest line."""
    return [key, item.get("tool_type"), item.get("timestamp"), len(str(item.get("output") or ""))]


def _archived_sources(archive_dir):
    found = set()
    try:
        with open(Path(archive_dir) / "manifest.jsonl", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    row = json.loads(line)
                    if row["source"][2] and Path(row["path"]).is_file():
                        found.add(tuple(row["source"]))
                except Exception:
                    continue
    except OSError:
        pass
    return found


def newest_within(items, archive_dir, key_of, budget=None):
    """The items to redact now, oldest first: not archived yet, not certain to be refused,
    and within the budget of one run (newest chosen first). Stops when its time is up."""
    end = _clock() + BACKFILL_SECONDS
    budget = 2 * ARCHIVE_CEILING if budget is None else budget
    done, chosen = _archived_sources(archive_dir), []
    for item in reversed(list(items)):
        try:
            if tuple(source_of(item, key_of(item.get("tool_use_id")))) in done:
                continue
            size = len(_bounded(str(item.get("output") or "")) or "")
        except Exception:
            continue
        if 0 < size <= budget:
            budget -= size
            chosen.append(item)
    for item in reversed(chosen):
        if _clock() >= end:
            return
        yield item


def cut_text(text, keep, mark="", **kw):
    """`text` when it fits, else its first `keep` characters, redacted before the cut."""
    if len(text) <= keep:
        return text
    safe = redact_for_cut(text, keep, **kw)
    return "" if safe is None else safe[:keep] + mark


def shown_list(paths):
    return [safe_path(path) for path in paths]


def shown_rows(rows, key):
    """Row dicts with one text field redacted; the stored rows are not touched."""
    return [dict(row, **{key: safe_path(row[key])}) for row in rows]


def shown_place(path):
    """A file name for "... in <name>"; plain words when hidden (emit_safety_gate needs a place it can parse)."""
    name = re.split(r"[\\/]", str(path))[-1]
    return name if safe_path(name) == name else "this file"


def read_hint(path, offset):
    """How to read the rest of a file. A hidden path is never offered as a Read argument."""
    shown = safe_path(path)
    if shown != str(path):
        return (f"For more lines: call Read on this file with offset={offset}, limit=200\n"
                "To load the entire file as-is, call Read on this file again.")
    # A real string literal: quotes, backslashes and newlines in a name stay one argument.
    quoted = json.dumps(shown, ensure_ascii=False)
    return (f'For more lines: Read(file_path={quoted}, offset={offset}, limit=200)\n'
            f'To load the entire file as-is, call Read(file_path={quoted}) again.')
