"""File paths on their way OUT of a lookup key: stored for display, shown, or injected.

Key columns (file_reads, cached_content, hint_serves, ...) keep the raw path, or
a re-read would stop matching. Every redaction here is credential_patterns'.
"""
import json
import re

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


def redact_for_cut(text, limit, margin=6000):
    """Redacted text for a caller that keeps the first `limit` characters, or None.

    Redaction shrinks text, so a secret cut at the edge of a bounded input could
    move into the kept part. The input therefore ends where no secret value can
    cross: at a line end. A PEM block may cross one, but a cut block is redacted
    to the end; user patterns may too, so they see the whole text. With no line
    end in reach, only text that stays the same with either quote closed at the
    edge is kept, back to the last space. The input is bounded because two
    patterns are quadratic in the length of one line.
    """
    try:
        import credential_patterns as cp
        edge = limit + margin
        if len(text) <= edge:
            return cp.redact_credentials(text)
        custom = cp.get_custom_patterns()
        if custom:
            text = cp._redact_custom(text, custom)
        end = text.find("\n", edge, edge + margin)
        if end != -1 or len(text) <= edge + margin:
            return cp.redact_credentials(text if end == -1 else text[:end])
        window = text[:edge + margin]
        keep = max(window.rfind(space) for space in " \t\n") + 1
        for close in ("", '"', "'"):
            safe = cp.redact_credentials(window + close)
            same = next((i for i, (a, b) in enumerate(zip(window, safe)) if a != b), len(safe))
            keep = min(keep, same)
        return window[:keep]
    except Exception:
        return None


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
