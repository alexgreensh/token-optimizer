"""The pinned baseline nets only the parent's own replayed replies from its messages."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "token-optimizer" / "scripts"))

import pytest  # noqa: E402
from test_transformation_card_fix import measure as _measure_fixture  # noqa: E402,F401


@pytest.fixture
def measure(monkeypatch, request):
    # Claude transcripts: only Claude's parser keeps the per-request detail this row is built
    # from, so a TO_TEST_RUNTIME run must not hand them to another runtime's parser.
    monkeypatch.setenv("TOKEN_OPTIMIZER_RUNTIME", "claude")
    return request.getfixturevalue("_measure_fixture")


def _line(kind, i, req=None):
    msg = {"role": kind, "content": [{"type": "text", "text": "t%s" % i}]}
    rec = {"type": kind, "timestamp": "2026-03-20T12:00:%02dZ" % (i % 60), "uuid": "%s-%s" % (kind, i), "message": msg}
    if req:
        rec["requestId"] = req
        msg.update(id="msg-" + req, model="claude-opus-4-8", usage={
            "input_tokens": 100, "output_tokens": 10, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0})
    return json.dumps(rec)


def _messages(measure, monkeypatch, taken):
    mod, tmp = measure
    path = Path(tmp) / "11111111-2222-3333-4444-555555555555.jsonl"
    path.write_text("\n".join(_line("assistant", i, "parent%d" % i) for i in range(10)) + "\n")
    child = path.with_suffix("") / "subagents" / "agent-a.jsonl"
    child.parent.mkdir(parents=True, exist_ok=True)
    child.write_text("\n".join(_line("assistant", i, "child%d" % i) for i in range(10)) + "\n")
    monkeypatch.setattr(mod, "_session_subagent_files", lambda *a, **k: [child])
    monkeypatch.setattr(mod, "_session_copy_files", lambda *a, **k: [])
    full = {"n": 1, **{f: 10 ** 6 for f in mod._SHARE_FIELDS}}
    row = mod._pretool_session_row(str(path), "2026-03-01", "2026-03-31", {k: dict(full) for k in taken})
    return row[8]


def test_nothing_replayed_keeps_all_ten(measure, monkeypatch):
    assert _messages(measure, monkeypatch, []) == 10


def test_replayed_subagent_requests_leave_parent_messages_alone(measure, monkeypatch):
    # 10 parent replies, all 10 delegated requests already counted elsewhere: 10 messages remain, not 0.
    assert _messages(measure, monkeypatch, ["child%d" % i for i in range(10)]) == 10


def test_replayed_parent_replies_are_still_netted(measure, monkeypatch):
    # 4 of the 10 parent replies were counted by another transcript: 6 remain.
    assert _messages(measure, monkeypatch, ["parent%d" % i for i in range(4)]) == 6


def test_codex_output_has_no_request_detail_so_no_row_is_priced(measure, monkeypatch):
    # _session_merged_requests is None for adapter output without request_usage (its documented
    # contract): no row at all, never a row with messages netted against the wrong requests.
    mod, tmp = measure
    import codex_session
    path = Path(tmp) / "rollout-2026-03-20T12-00-00-11111111-2222-3333-4444-555555555555.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in [
        {"timestamp": "2026-03-20T12:00:00Z", "type": "session_meta",
         "payload": {"id": "11111111-2222-3333-4444-555555555555", "cwd": "/x"}},
        {"timestamp": "2026-03-20T12:00:01Z", "type": "turn_context", "payload": {"model": "gpt-5.4"}},
        {"timestamp": "2026-03-20T12:00:02Z", "type": "event_msg", "payload": {"type": "user_message", "message": "hi"}},
        {"timestamp": "2026-03-20T12:00:03Z", "type": "event_msg", "payload": {"type": "token_count", "info": {
            "total_token_usage": {"input_tokens": 100, "cached_input_tokens": 0, "output_tokens": 10, "total_tokens": 110},
            "last_token_usage": {"input_tokens": 100, "cached_input_tokens": 0, "output_tokens": 10, "total_tokens": 110}}}},
    ]) + "\n")
    parsed = codex_session.parse_session_jsonl(path)
    assert parsed and parsed["total_output_tokens"] == 10 and "request_usage" not in parsed
    monkeypatch.setattr(mod, "_parse_session_jsonl", lambda *a, **k: codex_session.parse_session_jsonl(path))
    monkeypatch.setattr(mod, "_session_subagent_files", lambda *a, **k: [])
    monkeypatch.setattr(mod, "_session_copy_files", lambda *a, **k: [])
    assert mod._pretool_session_row(str(path), "2026-03-01", "2026-03-31", {}) is None


def _rec(kind, ts, i, req=None):
    rec = json.loads(_line(kind, i, req))
    rec["timestamp"] = ts
    return json.dumps(rec)


def test_unanswered_day_is_left_out_as_the_ledger_leaves_it_out(measure, monkeypatch):
    # Monday: a prompt and a billed reply. Tuesday: a prompt with no reply. The
    # ledger drops Tuesday (no usage), so the baseline counts Monday's 2 only.
    mod, tmp = measure
    path = Path(tmp) / "11111111-2222-3333-4444-555555555555.jsonl"
    path.write_text("\n".join([
        _rec("user", "2026-03-16T12:00:00Z", 1),
        _rec("assistant", "2026-03-16T12:00:05Z", 2, "mon"),
        _rec("user", "2026-03-17T12:00:00Z", 3)]) + "\n")
    monkeypatch.setattr(mod, "_session_subagent_files", lambda *a, **k: [])
    monkeypatch.setattr(mod, "_session_copy_files", lambda *a, **k: [])
    row = mod._pretool_session_row(str(path), "2026-03-01", "2026-03-31", {})
    assert row[8] == 2


def test_undated_multiday_count_is_missing_not_the_whole_session():
    import session_activity as sa
    reqs = {"a": {"day": "2026-03-16", "inp": 5, "out": 1, "cr": 0, "cc": 0},
            "b": {"day": "2026-03-17", "inp": 5, "out": 1, "cr": 0, "cc": 0}}
    parsed = {"message_count": 9, "request_usage": reqs}
    assert sa.window_messages(parsed, reqs, reqs, "2026-03-01", "2026-03-31", lambda k: k) is None
    one = {"a": reqs["a"]}
    single = {"message_count": 3, "request_usage": one}
    assert sa.window_messages(single, one, one, "2026-03-01", "2026-03-31", lambda k: k) == 3


def test_baseline_frozen_on_the_older_message_rule_is_recounted():
    import sqlite3
    from _measure import own_price_card
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE session_activity (date TEXT, input_tokens INT, output_tokens INT, "
                 "message_count INT, is_sidechain INT, usage_parser_version INT, messages_version INT)")
    conn.execute("INSERT INTO session_activity VALUES ('2026-03-16', 900, 100, 2, 0, 3, 1)")
    old = {"tokens": 1000, "messages": 3, "messages_basis": 2}
    assert own_price_card.lend_messages(old, conn, ("2026-03-01", "2026-03-31"), 3)
    assert old["messages"] == 2
    new = {"tokens": 1000, "messages": 2, "messages_basis": own_price_card.MESSAGES_BASIS}
    assert not own_price_card.lend_messages(new, conn, ("2026-03-01", "2026-03-31"), 3)
