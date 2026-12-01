"""File paths on their way OUT of a lookup key: stored for display, shown, or injected.

Key columns (file_reads, cached_content, hint_serves, ...) keep the raw path, or
a re-read would stop matching. Every redaction here is credential_patterns'.
"""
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
