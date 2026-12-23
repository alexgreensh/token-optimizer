"""Earlier compaction is counted against the window that was there before, with its costs."""
import json
import os
import sqlite3
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "skills/token-optimizer/scripts"
sys.path.insert(0, str(SCRIPTS))
import measure  # noqa: E402
from _measure import apply_safe, autocompact_advice as advice, earlier_compaction as ec  # noqa: E402

T0 = datetime(2026, 12, 1, 12)
CARD = {"input": 10.0, "output": 50.0, "cache_read": 1.0, "cache_write": 12.5, "cache_write_1h": 20.0}
MODEL = "claude-opus-5-5"


@pytest.fixture
def flat(monkeypatch):
    monkeypatch.setattr(ec.limit_units, "_resolve_card", lambda *a, **k: CARD)


def turn(second, context, read=None, written=0):
    return {"stamp": T0 + timedelta(seconds=second), "model": MODEL, "context": context,
            "cache_read": context if read is None else read, "cache_creation": written, "cache_creation_1h": 0}


def event(second, before=267_000, old=467_000, name="b"):
    return {"stamp": T0 + timedelta(seconds=second), "before": before, "after": 40_000, "summary_chars": 21_000,
            "old_fires_at": old, "boundary_id": name}


COST = (267_000 * 1 + 14_000 * 50 + 60_000 * 12.5 + 4 * 160_000 * 1) / 1e6  # one compaction, 100K left


def test_every_later_request_counts_past_ten(flat):
    turns = [turn(0, 267_000)] + [turn(10 + n, 100_000) for n in range(41)]
    row = ec.replay(measure, turns, [event(5)])["b"]
    assert row["cost_saved_usd"] == pytest.approx(40 * 107_000 / 1e6 - COST)
    assert row["tokens_saved"] == 40 * 107_000 and row["own_cost_usd"] == pytest.approx(COST)


def test_the_credit_ends_where_the_old_window_would_have_compacted(flat):
    # 107K apart: the other session reaches 467K when this one holds 360K. After that it holds 160K, less than this one.
    turns = [turn(0, 267_000), turn(10, 100_000), turn(11, 359_000), turn(12, 360_000), turn(13, 361_000)]
    row = ec.replay(measure, turns, [event(5)])["b"]
    later = (467_000 * 1 + 14_000 * 50 + 60_000 * 12.5 + 4 * 160_000 * 1) / 1e6
    assert row["cost_saved_usd"] == pytest.approx(107_000 / 1e6 + later - 200_000 / 1e6 - COST)


def test_a_session_that_ends_right_after_is_a_loss(flat):
    row = ec.replay(measure, [turn(0, 267_000), turn(10, 100_000)], [event(5)])["b"]
    assert row["cost_saved_usd"] == pytest.approx(-COST)


def test_any_other_compaction_ends_the_credit(flat):
    turns = [turn(0, 267_000), turn(10, 100_000), turn(11, 100_000), turn(20, 50_000), turn(21, 50_000)]
    row = ec.replay(measure, turns, [event(5)], [T0 + timedelta(seconds=15)])["b"]
    assert row["cost_saved_usd"] == pytest.approx(107_000 / 1e6 - COST)


def test_a_window_just_above_ours_is_worth_about_nothing(flat):
    turns = [turn(0, 267_000), turn(10, 100_000)] + [turn(20 + n, 100_000 + 40_000 * n) for n in range(5)]
    row = ec.replay(measure, turns, [event(5, old=275_000)])["b"]
    assert abs(row["cost_saved_usd"]) < COST / 4


@pytest.mark.parametrize("window,size", [(500_000, 467_000), (300_000, 267_000), (367_000, 367_000), (967_000, 967_000)])
def test_where_a_window_fires(window, size):
    assert ec.fires_at(window) == size


# --- which receipts count -------------------------------------------------

def receipt(place, after=300_000):
    item = {"id": "autocompact_window", "kind": "autocompact_window", "ok": True, "after": after, "previous_window": 500_000,
            "applied_at": "2026-11-24T16:01:00+00:00", "setting": {"place": place, "model": None}, "main_model": None}
    return {"status": "complete", "receipt_id": "r", "ts": "2026-12-23T18:00:00", "items": [item]}


@pytest.mark.parametrize("place,settings,process,count", [
    ("env", {"env": {"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "300000"}}, None, 1),
    ("env", {"env": {"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "300000"}}, "300000", 1),
    ("env", {"env": {"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "500000"}}, None, 0),   # changed back by hand
    ("env", {}, None, 0),                                                       # removed by hand
    ("settings", {"autoCompactWindow": 300_000}, None, 1),
    ("settings", {"autoCompactWindow": 300_000}, "300000", 0),                  # the environment wins
])
def test_a_receipt_counts_only_while_its_value_is_in_force(monkeypatch, place, settings, process, count):
    monkeypatch.delenv("CLAUDE_AUTOCOMPACT_PCT_OVERRIDE", raising=False)
    monkeypatch.delenv(ec.ENV_NAME, raising=False)
    if process:
        monkeypatch.setenv(ec.ENV_NAME, process)
    monkeypatch.setattr(apply_safe, "_receipts", lambda _: [receipt(place)])
    monkeypatch.setattr(measure, "_read_settings_json", lambda: (settings, None))
    assert len(advice._applications(measure)) == count


# --- transcripts to ledger ------------------------------------------------

def write_session(folder, sid, sizes, *, trigger="auto", boundary=None, prefix=None):
    """sizes: contexts in order, None = a compaction from the size before it."""
    start = datetime.now(timezone.utc) - timedelta(hours=2)
    rows, last = [], 0
    for n, size in enumerate(sizes):
        stamp = (start + timedelta(seconds=n * 5)).isoformat()
        if size is None:
            rows.append({"type": "system", "subtype": "compact_boundary", "timestamp": stamp, "uuid": boundary or f"{sid}-{n}",
                         "compactMetadata": {"trigger": trigger, "preTokens": last, "postTokens": 40_000}})
            rows.append({"type": "user", "isCompactSummary": True, "timestamp": stamp, "message": {"role": "user", "content": "s" * 21_000}})
            continue
        ident, last = f"{prefix or sid}-{n}", size
        rows.append({"type": "assistant", "requestId": ident, "timestamp": stamp, "sessionId": sid, "message": {
            "id": ident, "model": MODEL, "role": "assistant", "content": [], "usage": {
                "input_tokens": 0, "output_tokens": 1, "cache_read_input_tokens": size, "cache_creation_input_tokens": 0}}})
    path = folder / (sid + ".jsonl")
    path.write_text("".join(json.dumps(row, separators=(",", ":")) + "\n" for row in rows))
    return path


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    monkeypatch.setattr(measure, "SNAPSHOT_DIR", tmp_path)
    monkeypatch.setattr(measure, "TRENDS_DB", tmp_path / "trends.db")
    monkeypatch.setattr(advice, "_applications", lambda _: [
        {"start": datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=1), "end": None, "window": 300_000,
         "previous_window": 500_000, "receipt_id": "r", "model": None}])
    folder = tmp_path / "projects"
    folder.mkdir()

    def add(sizes, **kw):
        sid = kw.pop("sid", None) or str(uuid.uuid4())
        path, day = write_session(folder, sid, sizes, **kw), datetime.now().date().isoformat()
        conn = measure._init_trends_db()
        conn.execute("INSERT INTO session_log(jsonl_path,date,last_activity_day,session_uuid,is_sidechain) VALUES(?,?,?,?,0)", (str(path), day, day, sid))
        conn.commit()
        conn.close()
        return sid, path

    def rows():
        conn = sqlite3.connect(measure.TRENDS_DB)
        found = conn.execute("SELECT session_uuid,ROUND(cost_saved_usd,6) FROM savings_events WHERE event_type='autocompact_window_estimated' ORDER BY id").fetchall()
        conn.close()
        return found
    return SimpleNamespace(add=add, rows=rows, book=lambda: advice.refresh_bookings(measure))


LONG = [267_000, None] + [100_000] * 60
SHORT = [267_000, None, 100_000]


def test_gains_and_losses_are_both_booked_once(ledger):
    gain, loss = ledger.add(LONG)[0], ledger.add(SHORT)[0]
    assert ledger.book() == 2
    first = ledger.rows()
    amounts = dict(first)
    assert amounts[gain] > 0 > amounts[loss]
    assert ledger.book() == 0 and ledger.rows() == first


def test_a_second_compaction_adds_to_the_first(ledger):
    # 107K smaller after the first and 214K after the second; the old window is not reached.
    ledger.add([267_000, None] + [100_000] * 20 + [267_000, None] + [100_000] * 20)
    ledger.add([267_000, None] + [100_000] * 20)
    assert ledger.book() == 3
    rows = sorted(value for _, value in ledger.rows())
    card = advice.limit_units._resolve_card(measure, MODEL, per_request=True, full_input=100_000, as_of=datetime.now())
    assert rows[2] - rows[0] == pytest.approx(19 * 107_000 * card["cache_read"] / 1e6, rel=0.01)


def test_a_missing_transcript_keeps_its_booking(ledger):
    _, path = ledger.add(LONG)
    ledger.book()
    before = ledger.rows()
    path.unlink()
    assert ledger.book() == 0 and ledger.rows() == before


def test_a_copied_session_is_not_booked_again(ledger):
    sid, _ = ledger.add(LONG, boundary="same")
    ledger.book()
    before = ledger.rows()
    ledger.add(LONG, boundary="same", prefix=sid)
    ledger.add(LONG, boundary="same")  # request ids rewritten, compaction id kept
    assert ledger.book() == 0 and ledger.rows() == before


@pytest.mark.parametrize("sizes,kw", [
    (LONG, {"trigger": "manual"}),
    ([167_000, None] + [90_000] * 60, {}),   # a 200K model's own limit
    ([467_000, None] + [100_000] * 60, {}),  # the old window itself
])
def test_a_compaction_the_new_window_did_not_start_is_not_booked(ledger, sizes, kw):
    ledger.add(sizes, **kw)
    assert ledger.book() == 0 and ledger.rows() == []


def test_a_resume_starts_a_new_session_and_takes_no_credit_along(ledger):
    """The old session's credit stops at its last request, so a resume or handover booked for the next one never meets it."""
    old = ledger.add(LONG)[0]
    ledger.book()
    before = ledger.rows()
    ledger.add([60_000] * 40)
    assert ledger.book() == 0 and ledger.rows() == before and before[0][0] == old


def test_text_already_removed_by_us_is_not_credited_a_second_time(ledger):
    """Shorter outputs make the real context smaller. The credit starts from that size, so it goes down, never up."""
    ledger.add([267_000, None] + [100_000] * 60)
    ledger.book()
    full = ledger.rows()[0][1]
    ledger.add([257_000, None] + [100_000] * 60)
    ledger.book()
    assert ledger.rows()[1][1] < full


# --- a change made without our button ------------------------------------

@pytest.fixture
def changed(tmp_path, monkeypatch):
    monkeypatch.setattr(measure, "SNAPSHOT_DIR", tmp_path / "data")
    (tmp_path / "data").mkdir()
    monkeypatch.setattr(measure, "SETTINGS_PATH", tmp_path / "settings.json")
    monkeypatch.setattr(measure, "_is_foreign_runtime", lambda: False)
    now = {"env": {ec.ENV_NAME: "300000"}}
    monkeypatch.setattr(measure, "_read_settings_json", lambda: (now, None))
    moment = time.time() - 5 * 86400
    old = tmp_path / "settings.json.before"

    def backup(value="500000", when=moment):
        old.write_text(json.dumps({"env": {ec.ENV_NAME: value}} if value else {"model": "x"}))
        os.utime(old, (when, when))
        return old
    at = datetime.fromtimestamp(moment, timezone.utc).replace(tzinfo=None)
    sizes = [(at - timedelta(hours=n), 467_000) for n in range(1, 6)] + [(at + timedelta(hours=n), 268_000) for n in range(1, 6)]
    monkeypatch.setattr(ec, "_sizes", lambda facade, since: sizes)
    return SimpleNamespace(backup=backup, settings=now, sizes=sizes, moment=moment,
                           file=tmp_path / "data" / "apply_safe_receipts.jsonl")


def test_a_preview_writes_nothing_and_a_yes_writes_once(changed, monkeypatch):
    monkeypatch.delenv(ec.ENV_NAME, raising=False)
    monkeypatch.delenv("CLAUDE_AUTOCOMPACT_PCT_OVERRIDE", raising=False)
    shown = ec.record(measure, changed.backup())
    assert shown["ok"] and not shown["written"] and not changed.file.exists()
    done = ec.record(measure, changed.backup(), confirmed=True)
    assert done["written"] and done["receipt"]["recorded_afterwards"] and "not with its button" in done["receipt"]["note"]
    assert done["receipt"]["proof"]["median_before"] == 467_000
    assert not ec.record(measure, changed.backup(), confirmed=True)["ok"]
    assert len(changed.file.read_text().splitlines()) == 1
    found = advice._applications(measure)
    assert [(a["window"], a["previous_window"]) for a in found] == [(300_000, 500_000)]
    assert abs((found[0]["start"] - datetime.fromtimestamp(changed.moment, timezone.utc).replace(tzinfo=None)).total_seconds()) < 1


@pytest.mark.parametrize("case", ["no old value", "never bigger", "not our advice", "no compactions at the old size", "never took over", "unreadable"])
def test_a_change_without_proof_is_refused(changed, case):
    path = changed.backup({"no old value": None, "never bigger": "300000"}.get(case, "500000"))
    if case == "not our advice":
        changed.settings["env"][ec.ENV_NAME] = "250000"
    elif case == "no compactions at the old size":
        changed.sizes[:5] = [(stamp, 268_000) for stamp, _ in changed.sizes[:5]]
    elif case == "never took over":
        changed.sizes[5:] = [(stamp, 467_000) for stamp, _ in changed.sizes[5:]]
    elif case == "unreadable":
        path.write_text("{")
    result = ec.record(measure, path, confirmed=True)
    assert not result["ok"] and result["error"] and not changed.file.exists()
