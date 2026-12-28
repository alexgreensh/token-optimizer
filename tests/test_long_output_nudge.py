"""A long output that repeats gets the note alone, never its own text back."""
import json
import sqlite3
import uuid

from test_thrash_guard import _payload, _run_hook, _updated_stdout


def test_long_output_is_nudged_without_being_handed_back():
    """Past 30,000 characters Claude Code shows its own short preview. Handing the
    unchanged output back could put all of it in front of Claude instead."""
    sid = "test-thrash-" + uuid.uuid4().hex[:8]
    # Lines that share nothing: no compressor has anything to shorten.
    long_out = "\n".join(uuid.uuid5(uuid.NAMESPACE_OID, str(i)).hex for i in range(1800))
    payload = _payload("cat measurements.txt", long_out, sid)
    for _ in range(2):
        _run_hook(payload)
    out = json.loads(_run_hook(payload).stdout)["hookSpecificOutput"]
    assert "3 times" in out["additionalContext"]
    assert len(json.dumps(out.get("updatedToolOutput", ""))) < 30_000


LISTING = "total 5600\n" + "\n".join(
    f"-rw-r--r--    1 someone  wheel      1 Dec 22 22:34 module_{i:03d}_handler.txt" for i in range(700))


def _listing(stored, sid=""):
    """`ls -la` on 700 files as Claude Code hands it over: cut to exactly 30,000 characters, the whole kept in a file."""
    payload = json.loads(_payload("ls -la many", LISTING[:30_000], sid or "test-stored-" + uuid.uuid4().hex[:8]))
    if stored:
        payload["tool_response"].update(persistedOutputPath="/x/tool-results/b1.txt", persistedOutputSize=len(LISTING))
    return json.dumps(payload)


def test_an_output_claude_code_stored_is_neither_shortened_nor_booked(tmp_path, monkeypatch):
    """Claude Code shows its own 2 KB preview of it whatever a hook returns, so a saving would be made up."""
    monkeypatch.setenv("TOKEN_OPTIMIZER_SNAPSHOT_DIR", str(tmp_path))

    def booked():
        with sqlite3.connect(tmp_path / "trends.db") as conn:
            return conn.execute("SELECT count(*) FROM compression_events").fetchone()[0]
    shown = _updated_stdout(_run_hook(_listing(stored=False)))
    assert shown and len(shown) < 15_000 and booked() == 1
    assert _run_hook(_listing(stored=True)).stdout.strip() == "" and booked() == 1


def test_a_stored_output_that_repeats_gets_the_note_alone():
    sid = "test-stored-" + uuid.uuid4().hex[:8]
    for _ in range(2):
        _run_hook(_listing(stored=True, sid=sid))
    out = json.loads(_run_hook(_listing(stored=True, sid=sid)).stdout)["hookSpecificOutput"]
    assert "3 times" in out["additionalContext"] and "updatedToolOutput" not in out


def test_a_booked_saving_is_taken_back_only_when_the_transcript_shows_the_preview(tmp_path):
    import compression_verify as verify
    path = tmp_path / "s.jsonl"
    path.write_text("")
    conn = sqlite3.connect(tmp_path / "t.db")
    conn.execute("CREATE TABLE compression_events (id INTEGER PRIMARY KEY)")
    shown = {"stub": "<persisted-output>\nOutput too large (55.5KB).", "short": "short text", "missing": None}
    for event, key in enumerate(shown, 1):
        conn.execute("INSERT INTO compression_events VALUES (?)", (event,))
        verify.track(conn, event, {"tool_use_id": key, "transcript_path": str(path)}, LISTING[:30_000], "short text")
    conn.execute("INSERT INTO compression_events VALUES (4)")  # booked before the update: never tracked
    conn.commit()
    path.write_text("".join(json.dumps({"type": "user", "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": key, "content": text}]}}) + "\n" for key, text in shown.items() if text))
    for _ in range(2):
        verify.reconcile(conn)
        counted = conn.execute("SELECT id FROM compression_events c WHERE 1=1" + verify.view_filter(conn, "c")).fetchall()
        assert counted == [(2,), (3,), (4,)]
