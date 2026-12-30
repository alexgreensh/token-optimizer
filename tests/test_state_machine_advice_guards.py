import json
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/token-optimizer/scripts"))
import attachment_guard as guard

SID = "55aa4317-a139-4d04-8bd2-8ac19a725600"


def test_malformed_dedup_ledger_fails_open(tmp_path):
    ledger = guard._dedup_ledger_path(tmp_path, SID)
    ledger.parent.mkdir()
    ledger.write_text(json.dumps({"epoch_id": "epoch", "seen_hashes": 42}), encoding="utf-8")
    assert guard.dedup_additional_context(
        "advice", session_id=SID, epoch_id="epoch", snapshot_dir=tmp_path
    ) == ("advice", False)


def test_failed_receipt_write_retries_without_crashing_resolver(tmp_path):
    kwargs = dict(session_id=SID, epoch_id="epoch", snapshot_dir=tmp_path,
                  model="claude-sonnet-4-6")
    advice = "Repeated advice for the current task. " * 40
    assert guard.dedup_additional_context(advice, **kwargs) == (advice, False)
    assert guard.dedup_additional_context(advice, **kwargs) == (None, True)
    db = tmp_path / "trends.db"
    db.mkdir()
    resolve = dict(snapshot_dir=tmp_path, projects_dir=tmp_path / "projects", trends_db=db)
    assert guard.resolve(**resolve)["inserted_events"] == 0
    db.rmdir()
    assert guard.resolve(**resolve)["inserted_events"] == 1
    assert guard.resolve(**resolve)["inserted_events"] == 0
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM attachment_guard_receipts").fetchone() == (1,)


def test_candidate_cache_misses_when_transcript_selection_changes(tmp_path):
    import deterministic_candidates as candidates

    first = tmp_path / "first.jsonl"
    second = tmp_path / "second.jsonl"
    first.touch()
    second.touch()

    def run(path):
        return candidates.run("claude", [(path, 100.0)], lambda *args: 0,
                              cache_dir=tmp_path, budget_s=0)

    assert run(first)["cached"] is False
    assert run(first)["cached"] is True
    assert run(second)["cached"] is False


def test_unexpected_tool_diagnostic_stops_at_size_budget(tmp_path, monkeypatch):
    import read_cache

    log = tmp_path / "diagnostics" / "unexpected_tool_invocations.jsonl"
    log.parent.mkdir()
    with log.open("wb") as stream:
        stream.truncate(1024 * 1024)
    monkeypatch.setattr(read_cache, "SNAPSHOT_DIR", tmp_path)
    monkeypatch.setattr(sys, "argv", ["read_cache.py", "--quiet"])
    monkeypatch.setattr(read_cache, "read_stdin_hook_input",
                        lambda *_: {"tool_name": "Bash", "session_id": "test"})
    monkeypatch.setattr(read_cache, "_is_read_cache_disabled", lambda: False)
    read_cache.main()
    assert log.stat().st_size == 1024 * 1024
