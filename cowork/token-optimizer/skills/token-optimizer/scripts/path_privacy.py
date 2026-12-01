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
