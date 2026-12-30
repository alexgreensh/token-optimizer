"""#403: a harness-written row must never acquire user authority in a checkpoint."""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "skills" / "token-optimizer" / "scripts"))

from hermes_session import messages_to_transcript_records
from _measure import checkpoint_direction
import checkpoint_state


def _records(rows):
    return messages_to_transcript_records(rows)


def test_async_delegation_completion_is_not_a_user_record():
    rows = [
        {"id": 1, "role": "user", "content": "Ship it. Keep the old behaviour."},
        {"id": 2, "role": "user", "display_kind": "async_delegation_complete",
         "platform_message_id": '["async_delegation","demo",""]',
         "content": "[ASYNC DELEGATION BATCH COMPLETE]\nTASK: Review. Do not implement.\nResult: done."},
    ]
    records = _records(rows)
    assert [r["message"]["content"] for r in records] == ["Ship it. Keep the old behaviour."]


def test_genuine_user_row_keeps_a_stable_source_id():
    records = _records([{"id": 7, "role": "user", "content": "Always keep the old behaviour."}])
    assert records[0]["uuid"] == "hermes:7"


def test_older_schema_without_origin_columns_still_converts():
    # No display_kind and no platform_message_id: an older Hermes schema.
    records = _records([{"role": "user", "content": "Keep the old behaviour."}])
    assert len(records) == 1
    assert "uuid" not in records[0]


def test_checkpoint_constraints_exclude_the_delegated_instruction(tmp_path):
    rows = [
        {"id": 1, "role": "user", "content": "Ship it. Always keep the old behaviour."},
        {"id": 2, "role": "user", "display_kind": "async_delegation_complete",
         "platform_message_id": '["async_delegation","demo",""]',
         "content": "[ASYNC DELEGATION BATCH COMPLETE]\nTASK: Review. Do not implement or inspect source."},
    ]
    path = tmp_path / "synthetic.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in _records(rows)) + "\n")
    _, _, constraints = checkpoint_direction.scan(
        path, lambda r: r["message"]["content"], lambda t: t, checkpoint_state, 100_000)
    texts = [c["text"] for c in constraints]
    assert "Always keep the old behaviour." in texts
    assert not any("Do not implement" in t for t in texts)
    assert all(c["source"]["id"] for c in constraints)


# Saves made before the fix hold a subagent's orders with no source id, and each save copies
# the last one's rules, so without a recheck they would stay in the session for good.
DELEGATED = "TASK: Review the plan. Do not implement or inspect source."
USER_SAID = "Ship it. Always keep the old behaviour. Never touch the billing folder."


def _saved(text, ident=None):
    return {"text": text, "source": {"kind": "user_message", "id": ident}}


def _rows():
    return [
        {"id": 1, "role": "user", "content": USER_SAID},
        {"id": 2, "role": "user", "display_kind": "async_delegation_complete",
         "content": "[ASYNC DELEGATION BATCH COMPLETE]\n" + DELEGATED + " Never touch the billing folder."},
    ]


def test_an_old_save_loses_only_the_rules_a_harness_row_put_there():
    from hermes_session import without_harness_rules
    state = {"task": "x", "user_constraints": [
        _saved("Do not implement or inspect source."),
        _saved("Always keep the old behaviour."),
        _saved("Never touch the billing folder."),  # both said it: the person's word stands
        _saved("Only use tabs."),                    # in no row we can still read: kept
        _saved("Do not implement or inspect source.", "hermes:9"),
    ], "current_direction": [_saved("[ASYNC DELEGATION BATCH COMPLETE] … [cut] … inspect source.")]}
    cleaned = without_harness_rules(state, _rows())
    assert [c["text"] for c in cleaned["user_constraints"]] == [
        "Always keep the old behaviour.", "Never touch the billing folder.", "Only use tabs.",
        "Do not implement or inspect source."]
    assert cleaned["user_constraints"][-1]["source"]["id"] == "hermes:9"
    assert cleaned["current_direction"] == [] and cleaned["task"] == "x"
    assert len(state["user_constraints"]) == 5, "the caller's state is not changed"


def test_the_next_hermes_checkpoint_drops_a_contaminated_rule(tmp_path, monkeypatch):
    """End to end: a real Hermes state.db, a contaminated save on disk, then a new checkpoint."""
    import sqlite3
    import hermes_state
    import measure
    db, saves = tmp_path / "state.db", tmp_path / "checkpoints"
    saves.mkdir()
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, cwd TEXT)")
        conn.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, content TEXT, "
                     "display_kind TEXT, platform_message_id TEXT, timestamp REAL)")
        conn.execute("INSERT INTO sessions VALUES ('sess-403', ?)", (str(tmp_path),))
        for row in _rows():
            conn.execute("INSERT INTO messages VALUES (?, 'sess-403', 'user', ?, ?, NULL, 1.0)",
                         (row["id"], row["content"], row.get("display_kind")))
    monkeypatch.setattr(hermes_state, "state_db_path", lambda: db)
    monkeypatch.setattr(measure, "CHECKPOINT_DIR", saves)
    monkeypatch.setattr(measure, "_hermes_transcript_dir", lambda: tmp_path / "translated")
    (saves / "sess-403-20260101-000000.json").write_text(json.dumps({
        "session_id": "sess-403", "project_cwd": str(tmp_path),
        "task_state": {"user_constraints": [_saved("Do not implement or inspect source."), _saved("Only use tabs.")]}}))

    path = measure.hermes_checkpoint("sess-403", trigger="stop")

    assert path, "no checkpoint was written"
    text = Path(path).read_text()
    assert "Only use tabs." in text, "the earlier save was not carried forward, so this proves nothing"
    assert "inspect source" not in text
