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
