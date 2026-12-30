"""Regression tests for savings ledger transitions."""
import json
import sqlite3

from test_nudge_followthrough import assistant, boundary, nudge


class Prices:
    def _is_priced_model(self, model):
        return model == "sonnet"

    def _get_model_cost(self, model, fresh, written, cached, output):
        return cached / 1_000_000


def _ledger():
    conn = sqlite3.connect(":memory:")
    conn.execute("""CREATE TABLE savings_events (
        id INTEGER PRIMARY KEY, timestamp TEXT, event_type TEXT, tokens_saved INTEGER,
        cost_saved_usd REAL, session_id TEXT, session_uuid TEXT, detail TEXT,
        model TEXT, unjoinable INTEGER)""")
    conn.execute("""CREATE TABLE compression_events (
        timestamp TEXT, session_uuid TEXT, session_id TEXT, feature TEXT, verified INTEGER)""")
    return conn


def _enqueue(conn, transcript, stamp):
    conn.execute("""INSERT INTO nudge_events
        (session_uuid, kind, ts, context_tokens, transcript_path) VALUES (?, ?, ?, ?, ?)""",
        ("session", "compact", stamp, 1000, str(transcript)))
    conn.commit()


def test_late_nudge_does_not_book_an_already_credited_boundary(tmp_path):
    transcript = tmp_path / "session.jsonl"
    transcript.write_text("\n".join(map(json.dumps, [boundary(), assistant(11)])))
    with _ledger() as conn:
        nudge.resolve(Prices(), conn)
        for second in (1, 2):
            _enqueue(conn, transcript, f"2026-01-01T00:00:0{second}+00:00")
            nudge.resolve(Prices(), conn)

        assert conn.execute("SELECT tokens_saved FROM savings_events").fetchall() == [(900,)]
        assert conn.execute("SELECT status, savings_event_id FROM nudge_events ORDER BY id").fetchall() == [
            ("followed", 1), ("followed", None),
        ]


def test_failed_lever_job_survives_full_disk_until_quarantined(tmp_path, monkeypatch):
    from test_lever_materialize import lever_materialize

    queue = lever_materialize.queue_dir(tmp_path)
    queue.mkdir(parents=True)
    pending = queue / "broken.pending"
    pending.write_text("{")
    failed = pending.with_suffix(".failed")

    def disk_full(*args, **kwargs):
        import errno
        raise OSError(errno.ENOSPC, "disk full")

    with _ledger() as conn:
        with monkeypatch.context() as patch:
            patch.setattr(lever_materialize, "_atomic_write_json", disk_full)
            lever_materialize.drain_queue(object(), conn, snapshot_dir=tmp_path)
            assert pending.read_text() == "{"

        lever_materialize.drain_queue(object(), conn, snapshot_dir=tmp_path)
        assert not pending.exists()
        assert json.loads(failed.read_text())["state"] == "FAILED"
