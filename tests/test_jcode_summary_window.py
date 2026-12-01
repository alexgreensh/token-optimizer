#!/usr/bin/env python3
"""JCode summary counting: the --days window, unreadable or large ledgers,
FIFOs, and linear journal replay (5.13.86 review, findings 21, 27, 32).

All values are invented.
Run: python3 -m pytest tests/test_jcode_summary_window.py -v
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "skills" / "token-optimizer" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import jcode_doctor  # noqa: E402
import jcode_session as sess  # noqa: E402
import jcode_state as state  # noqa: E402

NOW = sess._parse_time("2026-11-30T12:00:00Z")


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


def _msg(mid, inp, out, ts=None):
    m = {"id": mid, "role": "assistant", "token_usage": {"input_tokens": inp, "output_tokens": out}}
    if ts:
        m["timestamp"] = ts
    return m


# --- finding 21: the window applies to dated requests -----------------------

def test_resumed_old_session_counts_only_requests_inside_the_window(home, capsys):
    (home / "sessions").mkdir()
    snap = {"id": "s_old", "created_at": "2026-03-01T00:00:00Z", "updated_at": "2026-11-29T00:00:00Z",
            "messages": [_msg("a1", 1000, 100, "2026-03-01T00:00:05Z"),
                         _msg("a2", 20, 5, "2026-11-29T00:00:05Z"),
                         _msg("a3", 3, 1)]}
    (home / "sessions" / "s_old.json").write_text(json.dumps(snap))
    (s,) = sess.collect(home, days=7, now=NOW)
    assert (s["requests"], s["input_tokens"], s["output_tokens"]) == (2, 23, 6)
    assert s["undated_requests"] == 1
    (life,) = sess.collect(home, days=None, now=NOW)
    assert life["input_tokens"] == 1023


def test_summary_json_and_text_label_each_scope(home, capsys):
    (home / "sessions").mkdir()
    snap = {"id": "s_1", "updated_at": "2099-01-01T00:00:00Z", "messages": [_msg("a", 4, 2)]}
    (home / "sessions" / "s_1.json").write_text(json.dumps(snap))
    assert sess.main(["summary", "--json", "--days", "7"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert "lifetime" in data["session_store"]["scope"] and data["session_store"]["undated_requests"] == 1
    assert "window" in data["turn_ledger"]["scope"]
    assert sess.main(["summary", "--days", "7"]) == 0
    assert "whole life" in capsys.readouterr().out


# --- finding 27: FIFO, unreadable and large ledgers -------------------------

@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs a FIFO")
def test_fifo_ledger_does_not_stall_the_summary(home, tmp_path):
    data = state.data_dir(home)
    data.mkdir()
    os.mkfifo(data / state.LEDGER_NAME)
    env = dict(os.environ, HOME=str(tmp_path), JCODE_HOME=str(home))
    run = subprocess.run([sys.executable, str(SCRIPTS / "jcode_session.py"), "summary", "--json"],
                         env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
    assert run.returncode == 1
    assert "not a regular file" in run.stderr


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs a FIFO")
def test_fifo_journal_does_not_stall_a_session_read(home):
    (home / "sessions").mkdir()
    snap = home / "sessions" / "s_1.json"
    snap.write_text(json.dumps({"id": "s_1", "messages": [_msg("a", 1, 1)]}))
    os.mkfifo(home / "sessions" / "s_1.journal.jsonl")
    import threading
    got = []
    worker = threading.Thread(target=lambda: got.append(sess.read_session(snap, home=home)), daemon=True)
    worker.start()
    worker.join(20)
    if worker.is_alive():  # unblock the stuck open so the run can finish
        fd = os.open(home / "sessions" / "s_1.journal.jsonl", os.O_WRONLY | os.O_NONBLOCK)
        os.close(fd)
        pytest.fail("reading a FIFO journal blocked")
    assert got[0]["requests"] == 1


def test_unreadable_ledger_is_not_reported_as_zero(home, capsys):
    (state.data_dir(home) / state.LEDGER_NAME).mkdir(parents=True)  # a folder, not a file
    assert sess.main(["summary", "--json"]) == 1
    data = json.loads(capsys.readouterr().out)
    assert data["turn_ledger"]["turns"] is None and data["turn_ledger"]["unreadable"]
    checks = {c["name"]: c for c in jcode_doctor.run_checks(home=home, env={})}
    assert checks["turn_end ledger"]["status"] == "fail"


def test_ledger_over_the_old_read_cap_is_still_counted(home, monkeypatch, capsys):
    ledger = state.data_dir(home) / state.LEDGER_NAME
    for i in range(3):
        state.append_jsonl(ledger, {"event": "turn_end", "ts": NOW + i, "session_id": "s",
                                    "usage": {"input_tokens": 10, "output_tokens": 1}}, home=home)
    monkeypatch.setattr(state, "_MAX_READ_BYTES", 64)  # the ledger is now "too big"
    monkeypatch.setattr(sess.time, "time", lambda: NOW + 10)
    assert sess.main(["summary", "--json"]) == 0
    led = json.loads(capsys.readouterr().out)["turn_ledger"]
    assert (led["turns"], led["input_tokens"]) == (3, 30)


# --- finding 32: linear replay, early exclusion -----------------------------

class CopyCountingList(list):
    copied = 0

    def __add__(self, other):
        CopyCountingList.copied += len(self) + len(other)
        return CopyCountingList(list.__add__(self, other))


def test_journal_replay_never_recopies_earlier_messages(home, monkeypatch):
    n = 200
    snap = home / "s_1.json"
    snap.write_text("{}")
    CopyCountingList.copied = 0
    monkeypatch.setattr(sess, "_load_json", lambda p, h=None: {
        "id": "s_1", "updated_at": "2026-11-30T00:00:00Z", "messages": CopyCountingList()})
    entries = [{"append_messages": [_msg(f"a{i}", 1, 1)]} for i in range(n)]
    monkeypatch.setattr(state, "read_jsonl", lambda *a, **k: entries)
    s = sess.read_session(snap)
    assert s["requests"] == n
    assert CopyCountingList.copied <= n


def test_session_outside_the_window_is_not_replayed(home, monkeypatch):
    (home / "sessions").mkdir()
    old = {"id": "s_old", "updated_at": "2025-01-01T00:00:00Z", "messages": [_msg("a", 1, 1)]}
    (home / "sessions" / "s_old.json").write_text(json.dumps(old))
    calls = []
    real_usage = sess._usage
    monkeypatch.setattr(sess, "_usage", lambda m: calls.append(m) or real_usage(m))
    assert sess.collect(home, days=7, now=NOW) == []
    assert calls == []
