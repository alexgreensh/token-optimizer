"""A dashboard build in which nothing changed does not read old sessions again (5.13.89)."""
import contextlib
import json
import os
from datetime import datetime, timedelta, timezone

import pytest

from test_lean_resume_carry import SID, _transcript, _turn, m  # noqa: F401 - m is a fixture
from test_weekly_full_savings import _turn as _call
from test_runway_resume_lean_addback import _wire, measure  # noqa: F401 - measure is a fixture

RECEIVER = "efab5678-1111-2222-3333-444455556666"


@contextlib.contextmanager
def _report(facade):
    """One report command: its own store connection and its own in-run memory."""
    from _measure import report_work, run_memo
    facade.SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)
    work = report_work.Pass(facade)
    work.connect()
    assert work.db is not None
    token = report_work._active.set(work)
    run_memo.begin(["dashboard"])
    try:
        yield
    finally:
        run_memo.end()
        report_work._active.reset(token)
        work.db.close()


def _counted(monkeypatch, owner, name):
    calls, real = [], getattr(owner, name)

    def counting(*args, **kwargs):
        calls.append(args)
        return real(*args, **kwargs)

    monkeypatch.setattr(owner, name, counting)
    return calls


def _resume(mod, carry, tmp_path, monkeypatch):
    old = _transcript(mod, tmp_path, monkeypatch, [_turn("2026-01-01T09:50:00Z", "old1", 120000)])
    note = json.dumps({"type": "attachment", "timestamp": "2026-01-01T10:00:00Z", "attachment": {
        "type": "hook_additional_context",
        "content": "[Token Optimizer] Cold-resume lean (session abcd1234, 2026-01-01): context"}})
    receiver = old.parent / (RECEIVER + ".jsonl")
    receiver.write_text("\n".join([note, _turn("2026-01-01T10:00:05Z", "new1", 150000),
                                   _turn("2026-01-01T10:00:10Z", "new2", 210000)]))
    row = {"id": 1, "timestamp": "2026-01-01T10:00:00", "session_id": SID, "session_uuid": SID, "tokens_saved": 120000,
           "cost_saved_usd": 1, "model": "opus", "detail": "warm cache-read receiver=" + RECEIVER}
    monkeypatch.setattr(carry, "_events", lambda **kw: [row])
    monkeypatch.setattr(mod, "_read_settings_json", lambda: ({}, None))
    for key in ("CLAUDE_CODE_AUTO_COMPACT_WINDOW", "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE"):
        monkeypatch.delenv(key, raising=False)
    return old, receiver, row


def test_a_resume_score_is_kept_for_the_next_report(m, tmp_path, monkeypatch):  # noqa: F811
    mod, carry = m
    _old, receiver, _row = _resume(mod, carry, tmp_path, monkeypatch)
    fresh = carry.verified_summary(days=30)
    assert fresh["events"] == 1
    scored = _counted(monkeypatch, carry, "_score_verified_event")
    with _report(mod):
        assert carry.verified_summary(days=30) == fresh
    assert len(scored) == 1
    with _report(mod):
        assert carry.verified_summary(days=30) == fresh
    assert len(scored) == 1, "an unchanged resume was scored again"
    receiver.write_text(receiver.read_text() + "\n" + _turn("2026-01-01T10:00:20Z", "new3", 215000))
    with _report(mod):
        grown = carry.verified_summary(days=30)
    assert len(scored) == 2 and grown["tokens_saved"] > fresh["tokens_saved"]


def test_a_kept_resume_score_follows_the_compaction_setting(m, tmp_path, monkeypatch):  # noqa: F811
    mod, carry = m
    _resume(mod, carry, tmp_path, monkeypatch)
    with _report(mod):
        wide = carry.verified_summary(days=30)
    monkeypatch.setenv("CLAUDE_CODE_AUTO_COMPACT_WINDOW", "300000")
    want = carry.verified_summary(days=30)
    assert want["tokens_saved"] < wide["tokens_saved"]
    with _report(mod):
        assert carry.verified_summary(days=30) == want


def test_a_kept_resume_score_follows_the_event_and_the_old_session(m, tmp_path, monkeypatch):  # noqa: F811
    mod, carry = m
    old, _receiver, row = _resume(mod, carry, tmp_path, monkeypatch)
    with _report(mod):
        before = carry.verified_summary(days=30)
    row["tokens_saved"] = 60000
    with _report(mod):
        assert carry.verified_summary(days=30)["tokens_saved"] < before["tokens_saved"]
    old.write_text(old.read_text() + _turn("2026-01-01T10:00:20Z", "old2", 130000) + "\n")
    with _report(mod):
        assert carry.verified_summary(days=30)["events"] == 0  # the old session went on


def test_a_subagent_verdict_is_kept_until_the_file_changes(measure, tmp_path, monkeypatch):  # noqa: F811
    path = tmp_path / "s.jsonl"
    path.write_text(json.dumps(_call("a", "2026-09-04T00:00:00Z")) + "\n")
    read = _counted(monkeypatch, measure, "_classify_jsonl_is_sidechain")
    for _build in range(2):
        with _report(measure):
            assert measure._scan_jsonl_is_sidechain(path) is False
    assert len(read) == 1
    path.write_text(json.dumps(dict(_call("a", "2026-09-04T00:00:00Z"), isSidechain=True)) + "\n")
    with _report(measure):
        assert measure._scan_jsonl_is_sidechain(path) is True
    assert len(read) == 2
    with _report(measure):
        assert measure._scan_jsonl_is_sidechain(tmp_path / "gone.jsonl") is None


def test_a_week_of_activity_is_parsed_once_per_window(measure, tmp_path, monkeypatch):  # noqa: F811
    path = tmp_path / "week.jsonl"
    path.write_text("\n".join(json.dumps(_call(rid, ts)) for rid, ts in (
        ("one", "2026-09-04T00:00:00Z"), ("two", "2026-09-06T00:00:00Z"))))
    conn = measure._init_trends_db()
    conn.execute("INSERT INTO session_log (jsonl_path,date,input_tokens,output_tokens,api_calls) VALUES (?,?,?,?,?)",
                 (str(path), "2026-09-04", 1, 0, 1))
    conn.commit()
    monkeypatch.setattr(measure, "_find_subagent_jsonl_files", lambda p: [])
    calls = _counted(monkeypatch, measure, "_parse_session_jsonl")

    def parsed():  # this file only: a worker left by an earlier test may parse its own
        return sum(1 for args in calls if str(args[0]) == str(path))

    start, now = datetime(2026, 9, 3, tzinfo=timezone.utc), datetime.now(timezone.utc) + timedelta(minutes=1)

    def price(since, until):
        with _report(measure):
            return measure._price_parent_activity_window(conn, since, until, "anthropic")

    first = price(start, now)
    assert first["api_calls"] == 2 and parsed() == 1
    assert price(start, now + timedelta(minutes=5)) == first and parsed() == 1
    # Another start is another slice, and an end before the last write is never kept.
    assert price(start + timedelta(days=2), now)["api_calls"] == 1 and parsed() == 2
    assert price(start, datetime(2026, 9, 5, tzinfo=timezone.utc))["api_calls"] == 1 and parsed() == 3
    assert price(start, now) == first and parsed() == 4, "the cut week was not kept as the whole one"
    conn.close()


def test_a_line_written_while_the_week_is_read_is_not_lost(measure, tmp_path, monkeypatch):  # noqa: F811
    from _measure import report_work
    path = tmp_path / "week.jsonl"
    path.write_text(json.dumps(_call("one", "2026-09-04T00:00:00Z")) + "\n")
    conn = measure._init_trends_db()
    conn.execute("INSERT INTO session_log (jsonl_path,date,input_tokens,output_tokens,api_calls) VALUES (?,?,?,?,?)",
                 (str(path), "2026-09-04", 1, 0, 1))
    conn.commit()
    monkeypatch.setattr(measure, "_find_subagent_jsonl_files", lambda p: [])
    start, now = datetime(2026, 9, 3, tzinfo=timezone.utc), datetime.now(timezone.utc) + timedelta(minutes=1)
    real, late = report_work.checkpoint, now + timedelta(seconds=1)

    def rest():  # the pause between two files, right before this one is read
        real()
        if path.read_text().count("\n") == 1:
            with path.open("a") as out:
                out.write(json.dumps(_call("two", late.strftime("%Y-%m-%dT%H:%M:%SZ"))) + "\n")
            os.utime(path, (late.timestamp(), late.timestamp()))
    monkeypatch.setattr(report_work, "checkpoint", rest)
    calls = []
    for until in (now, now + timedelta(minutes=5)):
        with _report(measure):
            calls.append(measure._price_parent_activity_window(conn, start, until, "anthropic")["api_calls"])
    assert calls == [1, 2]
    conn.close()


def test_the_runway_card_does_not_price_the_week_without_need(measure, monkeypatch):  # noqa: F811
    _wire(measure, monkeypatch, resume_lean_usd=18.32)
    asked = []
    monkeypatch.setattr(measure, "_weekly_full_savings", lambda **kw: asked.append(kw), raising=False)
    assert measure.runway_snapshot()["weekly_full_value"] is None
    assert asked == []


def test_one_report_scans_the_connectors_once(measure, tmp_path, monkeypatch):  # noqa: F811
    from _measure import run_memo, transcript_product as tp
    folder = tmp_path / "projects" / "-repo"
    folder.mkdir(parents=True)
    path, now = folder / "s.jsonl", [100.0]
    path.write_text(json.dumps(_call("one", datetime.now(timezone.utc).isoformat())) + "\n")
    monkeypatch.setattr(run_memo.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(measure, "detect_runtime", lambda: "claude")
    monkeypatch.setattr(measure, "_find_all_jsonl_files", lambda days=None: [(path, path.stat().st_mtime, "-repo")])
    scans = _counted(monkeypatch, tp, "scan")
    with _report(measure):
        tp.from_facade(measure)["listing"]["spoiled"] = True
        path.write_text(path.read_text() * 2)  # a session that is being written
        assert "spoiled" not in tp.from_facade(measure)["listing"]
        assert len(scans) == 1
        now[0] += run_memo.LISTING_S + 1
        tp.from_facade(measure)
        assert len(scans) == 2, "a long build looks again"
    tp.from_facade(measure)
    tp.from_facade(measure)
    assert len(scans) == 4, "outside a report nothing is remembered"


def test_one_report_lists_the_transcripts_once_a_minute(measure, tmp_path, monkeypatch):  # noqa: F811
    from _measure import run_memo
    folder = tmp_path / "home" / "projects" / "-repo"
    folder.mkdir(parents=True)
    monkeypatch.setattr(measure, "CLAUDE_DIR", tmp_path / "home")
    monkeypatch.setattr(measure, "detect_runtime", lambda: "claude")
    now = [100.0]
    monkeypatch.setattr(run_memo.time, "monotonic", lambda: now[0])
    (folder / "one.jsonl").write_text("{}\n")

    def names(days=30):
        return sorted(row[0].name for row in measure._find_all_jsonl_files(days=days))

    with _report(measure):
        assert names() == ["one.jsonl"]
        measure._find_all_jsonl_files(days=30).clear()  # a caller owns its list
        (folder / "two.jsonl").write_text("{}\n")
        assert names() == ["one.jsonl"]
        assert names(days=7) == ["one.jsonl", "two.jsonl"], "another window is another listing"
        now[0] += run_memo.LISTING_S + 1
        assert names() == ["one.jsonl", "two.jsonl"], "a long build must see new sessions"
    (folder / "three.jsonl").write_text("{}\n")
    assert len(names()) == 3, "outside a report every listing is fresh"


@pytest.mark.parametrize("which", ["old", "receiver"])
def test_a_score_from_an_unreadable_transcript_is_not_kept(m, tmp_path, monkeypatch, which):  # noqa: F811
    """Rights come back without a new time or size: only not keeping the 0 heals it."""
    mod, carry = m
    old, receiver, _row = _resume(mod, carry, tmp_path, monkeypatch)
    good = carry.verified_summary(days=30)
    assert good["events"] == 1
    shut = {"old": old, "receiver": receiver}[which]
    real_open, real_builtin = type(old).open, open

    def refuse(path, *args, **kwargs):
        if str(path) == str(shut):
            raise PermissionError(13, "no rights", str(path))
        return real_open(path, *args, **kwargs)

    with monkeypatch.context() as closed:
        closed.setattr(type(old), "open", refuse)
        with _report(mod):
            assert carry.verified_summary(days=30)["events"] == 0
    assert open is real_builtin
    with _report(mod):
        assert carry.verified_summary(days=30) == good


@pytest.mark.parametrize("name", ["PRICING_TIERS", "OPENAI_MODEL_PRICING", "OPENAI_LONG_CONTEXT_PRICING",
                                  "GEMINI_MODEL_PRICING", "GEMINI_LONG_CONTEXT_PRICING", "DATED_PRICES",
                                  "ANTHROPIC_LONG_CONTEXT_INPUT_THRESHOLD", "OPENAI_LONG_CONTEXT_INPUT_THRESHOLD",
                                  "GEMINI_LONG_CONTEXT_INPUT_THRESHOLD"])
def test_every_price_list_is_part_of_a_priced_result(measure, monkeypatch, name):  # noqa: F811
    from _measure import report_work
    before = report_work.Pass(measure).prices()
    assert report_work.Pass(measure).prices() == before
    value = getattr(measure, name)
    monkeypatch.setattr(measure, name, dict(value, added={"input": 1}) if isinstance(value, dict) else value + 1)
    assert report_work.Pass(measure).prices() != before


def test_a_new_subagent_rule_asks_again(measure, tmp_path, monkeypatch):  # noqa: F811
    from _measure import report_work
    path = tmp_path / "s.jsonl"
    path.write_text(json.dumps(_call("a", "2026-09-04T00:00:00Z")) + "\n")
    read = _counted(monkeypatch, measure, "_classify_jsonl_is_sidechain")
    for rules in (1, 1, 2):
        monkeypatch.setattr(report_work, "SIDECHAIN_RULES", rules)
        with _report(measure):
            measure._scan_jsonl_is_sidechain(path)
    assert len(read) == 2


def test_the_coach_reads_sessions_that_are_quiet(measure, monkeypatch):  # noqa: F811
    from _measure import report_work
    now = 1_000_000.0
    monkeypatch.setattr(report_work.time, "time", lambda: now)
    growing, quiet, older = ("a", now - 60, "p"), ("b", now - 3700, "p"), ("c", now - 9000, "p")
    assert report_work.settled([growing, quiet, older]) == [quiet, older]
    assert report_work.settled([growing]) == [growing], "a first session still gets its findings"
