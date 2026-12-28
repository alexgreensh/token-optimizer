"""Seed confirmed deliveries so void and report tests exercise counted events."""


def confirm_archive(conn, event_id, sid):
    import archive_verify

    conn.execute(archive_verify._SCHEMA)
    inserted = conn.execute(
        "INSERT INTO archive_verifications(tool_use_id, session_id, event_id, verdict) "
        "VALUES (?, ?, ?, 'pointer')", (str(event_id), sid, event_id))
    assert inserted.rowcount == 1
    assert conn.execute(
        "SELECT v.verdict FROM archive_verifications v JOIN savings_events e "
        "ON e.id=v.event_id AND e.session_id=v.session_id "
        "WHERE e.id=? AND e.event_type='tool_archive'", (event_id,)).fetchone()[0] == "pointer"
