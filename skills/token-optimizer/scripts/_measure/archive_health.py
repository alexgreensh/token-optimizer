"""Archive replacement health for the dashboard and doctor (see scripts/archive_verify.py)."""


def replacement_check(facade):
    """Health of archive replacements, read back from transcripts. Never raises."""
    try:
        import archive_verify
        conn = facade.sqlite3.connect(facade.TRENDS_DB.resolve().as_uri() + "?mode=ro", uri=True, timeout=1.0)
        try:
            return archive_verify.health(conn)
        finally:
            conn.close()
    except Exception:
        return {"status": "unknown", "verified": 0, "full": 0, "full_streak": 0}


def note_removed_secrets(facade, shown):
    """Say that a saved copy differs from the original. On stderr, because
    stdout is the stored text as stored."""
    places = shown.count("[CREDENTIAL REDACTED:")
    if places:
        print(f"[Token Optimizer] Secrets are removed from saved copies: {places} "
              f"{'place reads' if places == 1 else 'places read'} [CREDENTIAL REDACTED: ...] here. "
              "The original values are not stored.", file=facade.sys.stderr)
