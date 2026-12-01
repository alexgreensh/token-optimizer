#!/usr/bin/env python3
"""JCode turn ledger and session summary: no working directory is stored or
exported (5.13.86 review, finding 5).

All paths and values are invented.
Run: python3 -m pytest tests/test_jcode_summary_privacy.py -v
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "skills" / "token-optimizer" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import jcode_hook_bridge as bridge  # noqa: E402
import jcode_session as sess  # noqa: E402
import jcode_state as state  # noqa: E402

SECRET_DIR = "/work/clone-ghp_FAKEexampleTOKEN0000/app"


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    jhome = tmp_path / ".jcode"
    jhome.mkdir()
    monkeypatch.setenv("JCODE_HOME", str(jhome))
    monkeypatch.delenv("TOKEN_OPTIMIZER_JCODE_HOME", raising=False)
    for key in list(os.environ):
        if key.startswith("JCODE_HOOK"):
            monkeypatch.delenv(key, raising=False)
    return jhome


def test_turn_rows_never_store_the_working_directory(home):
    env = {"JCODE_HOOK_SESSION_ID": "s_1", "JCODE_HOOK_CWD": SECRET_DIR,
           "JCODE_HOOK_INPUT_TOKENS": "12", "JCODE_HOOK_OUTPUT_TOKENS": "3"}
    payload = {"cwd": SECRET_DIR}
    row = state.turn_record(env, payload, now=1.0)
    assert "cwd" not in row and SECRET_DIR not in json.dumps(row)
    assert bridge.handle("turn_end", dict(env, JCODE_HOOK_PAYLOAD=json.dumps(payload)))
    raw = (state.data_dir(home) / state.LEDGER_NAME).read_text()
    assert "ghp_FAKE" not in raw


def test_summary_json_never_exports_the_working_directory(home, capsys):
    (home / "sessions").mkdir()
    snap = {"id": "s_1", "working_dir": SECRET_DIR, "updated_at": "2026-11-30T10:00:00Z",
            "messages": [{"id": "a", "role": "assistant",
                          "token_usage": {"input_tokens": 5, "output_tokens": 2}}]}
    (home / "sessions" / "s_1.json").write_text(json.dumps(snap))
    (home / "sessions" / "s_1.journal.jsonl").write_text(
        json.dumps({"meta": {"working_dir": SECRET_DIR + "/sub"}}) + "\n")
    assert sess.main(["summary", "--json", "--days", "100000"]) == 0
    out = capsys.readouterr().out
    assert "ghp_FAKE" not in out and "working_dir" not in out
    assert json.loads(out)["session_store"]["requests"] == 1
