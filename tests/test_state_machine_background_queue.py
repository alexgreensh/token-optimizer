import sqlite3
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/token-optimizer/scripts"))

import hook_bg_queue as queue


def test_malformed_payload_does_not_block_following_savings_job(tmp_path):
    with patch.object(queue, "_consent_allows", return_value=True):
        queue.publish_job(
            tmp_path, "savings_event", ["invalid payload"], event_id="bad", spawn_worker=False
        )
        queue.publish_job(
            tmp_path, "savings_event", {"tokens_saved": 10}, event_id="good", spawn_worker=False
        )
        assert queue.drain_queue(tmp_path) == 1

    directory = tmp_path / "session-store" / ".bg-queue"
    assert (directory / "bad.failed").exists()
    assert not list(directory.glob("*.pending"))
    with sqlite3.connect(tmp_path / "trends.db") as conn:
        assert conn.execute("SELECT id FROM bg_job_receipts").fetchall() == [("good",)]
        assert conn.execute("SELECT tokens_saved FROM savings_events").fetchall() == [(10,)]


def test_receipt_database_busy_during_setup_keeps_job_for_retry(tmp_path):
    queue.publish_job(
        tmp_path, "savings_event", {"tokens_saved": 10}, event_id="retry", spawn_worker=False
    )
    db = tmp_path / "trends.db"
    conn = sqlite3.connect(db)
    try:
        conn.execute("BEGIN EXCLUSIVE")
        with patch.object(queue, "_consent_allows", return_value=True):
            assert queue.drain_queue(tmp_path) == 0
    finally:
        conn.close()

    with patch.object(queue, "_consent_allows", return_value=True):
        assert queue.drain_queue(tmp_path) == 1
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT id FROM bg_job_receipts").fetchall() == [("retry",)]
        assert conn.execute("SELECT tokens_saved FROM savings_events").fetchall() == [(10,)]
