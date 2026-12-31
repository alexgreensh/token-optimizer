"""Earlier compaction is counted against the window that was there before, with its costs."""
import json
import sqlite3
import sys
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


# One compaction with 100K left: one read, what the summary call adds, the summary, 5K read back in, the first request after it, 0.6 extra.
OWN = (267_000 + 8_100 * 10 + 3_200 * 12.5 + 8_750 * 50 + 5_000 * 12.5 + 100_000 + 0.6 * 105_000) / 1e6
COST = OWN - 267_000 / 1e6  # the larger session pays for that request too
GAP = 267_000 - 100_000 - 5_000
ALONE = 0.6  # of the requests after a compaction, this many only our session makes: charged, never credited


def test_every_later_request_counts_past_ten(flat):
    turns = [turn(0, 267_000)] + [turn(10 + n, 100_000) for n in range(41)]
    row = ec.replay(measure, turns, [event(5)])["b"]
    assert row["cost_saved_usd"] == pytest.approx((40 - ALONE) * GAP / 1e6 - COST)
    assert row["tokens_saved"] == pytest.approx((40 - ALONE) * GAP, abs=1) and row["own_cost_usd"] == pytest.approx(OWN)


def test_the_credit_ends_where_the_old_window_would_have_compacted(flat):
    # 162K apart: the other session reaches 467K when this one holds 305K. After that it holds 105K, less than this one.
    turns = [turn(0, 267_000), turn(10, 100_000), turn(11, 304_000), turn(12, 305_000), turn(13, 306_000)]
    row = ec.replay(measure, turns, [event(5)])["b"]
    # Our own request there reads 305K and writes its newest 1K at 12.5 instead of 1.
    later = OWN + (467_000 - 267_000 - 305_000 - 1_000 * 11.5) / 1e6
    assert row["cost_saved_usd"] == pytest.approx((1 - ALONE) * GAP / 1e6 + later - 200_000 / 1e6 - COST)


def test_what_is_read_back_in_is_not_charged_again_as_new_text(flat):
    # The other session compacts at our first later request, which holds 206K more: 5K of it was read back in and is in OWN.
    row = ec.replay(measure, [turn(0, 267_000), turn(10, 100_000), turn(11, 306_000)], [event(5)])["b"]
    theirs = OWN + (467_000 - 267_000) / 1e6
    assert row["cost_saved_usd"] == pytest.approx(theirs - (306_000 + 201_000 * 11.5) / 1e6 - COST)


def test_a_session_that_ends_right_after_is_a_loss(flat):
    row = ec.replay(measure, [turn(0, 267_000), turn(10, 100_000)], [event(5)])["b"]
    assert row["cost_saved_usd"] == pytest.approx(-COST)


def test_any_other_compaction_ends_the_credit(flat):
    turns = [turn(0, 267_000), turn(10, 100_000), turn(11, 100_000), turn(20, 50_000), turn(21, 50_000)]
    row = ec.replay(measure, turns, [event(5)], [T0 + timedelta(seconds=15)])["b"]
    # One later request, and the other compaction itself, which reads the larger session too.
    assert row["cost_saved_usd"] == pytest.approx((1 - ALONE + 1) * GAP / 1e6 - COST)


def test_an_error_line_of_claude_code_does_not_end_the_credit(flat, monkeypatch):
    priced = ec.limit_units._resolve_card
    monkeypatch.setattr(ec.limit_units, "_resolve_card", lambda facade, model, **kw: None if model == "<synthetic>" else priced(facade, model, **kw))
    turns = [turn(0, 267_000), turn(10, 100_000), turn(12, 100_000)]
    clean = ec.replay(measure, turns, [event(5)])["b"]["cost_saved_usd"]
    assert ec.replay(measure, turns + [dict(turn(11, 0), model="<synthetic>")], [event(5)])["b"]["cost_saved_usd"] == clean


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
    ("settings", {"autoCompactWindow": 300_000}, "abc", 1),                     # unless Claude Code cannot read it
])
def test_a_receipt_counts_only_while_its_value_is_in_force(monkeypatch, place, settings, process, count):
    monkeypatch.delenv("CLAUDE_AUTOCOMPACT_PCT_OVERRIDE", raising=False)
    monkeypatch.delenv(ec.ENV_NAME, raising=False)
    if process:
        monkeypatch.setenv(ec.ENV_NAME, process)
    monkeypatch.setattr(apply_safe, "_receipts", lambda _: [receipt(place)])
    monkeypatch.setattr(measure, "_read_settings_json", lambda: (settings, None))
    assert len(advice._applications(measure)) == count


@pytest.mark.parametrize("before,exists,size", [(367_000, True, 334_000), (None, False, 367_000), (500_000, True, 467_000)])
def test_a_window_set_by_hand_fires_below_its_value(monkeypatch, before, exists, size):
    monkeypatch.delenv("CLAUDE_AUTOCOMPACT_PCT_OVERRIDE", raising=False)
    monkeypatch.delenv(ec.ENV_NAME, raising=False)
    row = receipt("settings")
    row["items"][0].update(before=before, previous_window=before or 367_000)
    row["items"][0].setdefault("setting", {})["before_exists"] = exists
    monkeypatch.setattr(apply_safe, "_receipts", lambda _: [row])
    monkeypatch.setattr(measure, "_read_settings_json", lambda: ({"autoCompactWindow": 300_000}, None))
    assert advice._applications(measure)[0]["old_fires_at"] == size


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
    monkeypatch.setattr(advice, "_applications", lambda *_: [
        {"start": datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=1), "end": None, "window": 300_000,
         "previous_window": 500_000, "receipt_id": "r", "model": None}])
    folder = tmp_path / "projects"
    folder.mkdir()

    def add(sizes, **kw):
        sid, script = kw.pop("sid", None) or str(uuid.uuid4()), kw.pop("script", 0)
        path, day = write_session(folder, sid, sizes, **kw), datetime.now().date().isoformat()
        conn = measure._init_trends_db()
        conn.execute("INSERT INTO session_log(jsonl_path,date,last_activity_day,session_uuid,is_sidechain) VALUES(?,?,?,?,?)", (str(path), day, day, sid, script))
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


def test_sessions_a_script_started_count_with_their_loss(ledger):
    ledger.add(SHORT, script=1)
    assert ledger.book() == 1 and ledger.rows()[0][1] < 0


def test_a_second_compaction_adds_to_the_first(ledger):
    # 162K smaller after the first and 324K after the second; the old window is not reached. The second
    # compaction's own request counts too: the other session is 162K larger there already.
    ledger.add([267_000, None] + [100_000] * 20 + [267_000, None] + [100_000] * 20)
    ledger.add([267_000, None] + [100_000] * 20)
    assert ledger.book() == 3
    rows = sorted(value for _, value in ledger.rows())
    card = advice.limit_units._resolve_card(measure, MODEL, per_request=True, full_input=100_000, as_of=datetime.now())
    assert rows[2] - rows[0] == pytest.approx((20 - ALONE) * GAP * card["cache_read"] / 1e6, rel=0.01)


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

DAY = datetime(2026, 11, 24, 16)


def history(old=467_000, new=267_000, count=12, after=12):
    """Compactions one hour apart: `count` at the old size, then `after` at the new one."""
    return ([(DAY - timedelta(hours=count - n), old + n) for n in range(count)]
            + [(DAY + timedelta(hours=n), new + n) for n in range(after)])


def test_the_change_is_found_in_the_sessions():
    found = ec.find_change(history(), 300_000)
    assert (found["at"], found["before"], found["after"]) == (DAY, 12, 12)
    assert ec.old_window(found["old_size"]) == 500_000


def test_smaller_models_and_a_few_strays_do_not_hide_it():
    strays = [(DAY - timedelta(hours=30), 267_000), (DAY + timedelta(minutes=90), 467_000)]
    small = [(DAY + timedelta(hours=n, minutes=5), 167_000) for n in range(-9, 9)]
    assert ec.find_change(sorted(history() + strays + small), 300_000)["at"] == DAY


@pytest.mark.parametrize("sizes", [
    [], history(count=9), history(after=9),
    history()[:12] + [(DAY + timedelta(hours=n), 267_000 if n % 2 else 467_000) for n in range(24)],  # both sizes go on
    [(DAY - timedelta(hours=n), 310_000 + 40_000 * n) for n in range(12, 0, -1)] + history(count=0),   # no one old size
    history(old=267_000),                                                                              # always this size
])
def test_an_unclear_history_is_no_proof(sizes):
    assert ec.find_change(sizes, 300_000) is None


@pytest.mark.parametrize("size,window", [(467_080, 500_000), (967_000, 367_000), (367_200, 367_000), (767_000, 800_000)])
def test_claude_codes_own_defaults_count_as_todays(size, window):
    assert ec.old_window(size) == window


@pytest.fixture
def changed(tmp_path, monkeypatch):
    monkeypatch.setattr(measure, "SNAPSHOT_DIR", tmp_path / "data")
    (tmp_path / "data").mkdir()
    monkeypatch.setattr(measure, "_is_foreign_runtime", lambda: False)
    for name in (ec.ENV_NAME, "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE"):
        monkeypatch.delenv(name, raising=False)
    now = SimpleNamespace(settings={"env": {ec.ENV_NAME: "300000"}}, sizes=history(), file=tmp_path / "data" / "apply_safe_receipts.jsonl",
                          backup=tmp_path / "settings.json.before")
    monkeypatch.setattr(measure, "_read_settings_json", lambda: (now.settings, None))
    monkeypatch.setattr(ec, "_sizes", lambda facade: now.sizes)
    monkeypatch.setattr(advice, "preview_usd", lambda facade, receipt: 12.5)
    now.backup.write_text(json.dumps({"env": {ec.ENV_NAME: "500000"}}))
    return now


@pytest.mark.parametrize("settings,models", [
    ({"env": {ec.ENV_NAME: "300000"}, "autoCompactWindow": 400_000}, [None]),
    ({"autoCompactWindow": 300_000}, [None]),
    ({"modelSettings": {MODEL: {"autoCompactWindow": 300_000}, "other": {}}}, [MODEL]),
])
def test_a_preview_writes_nothing_and_a_yes_writes_once(changed, settings, models):
    changed.settings = settings
    shown = ec.record(measure)
    assert shown["ok"] and not shown["written"] and shown["estimate_usd"] == 12.5 and not changed.file.exists()
    done = ec.record(measure, confirmed=True)
    assert done["written"] and "not with its button" in done["receipt"]["note"]
    assert not ec.record(measure, confirmed=True)["ok"]
    lines = changed.file.read_text().splitlines()
    assert len(lines) == 1 and json.loads(lines[0])["confirmed_by_user"] is True
    found = advice._applications(measure)
    assert [(a["window"], a["previous_window"], a["model"], a["start"]) for a in found] == [(300_000, 500_000, m, DAY) for m in models]


@pytest.mark.parametrize("case", ["not our advice", "no change", "claude code did it itself", "backup disagrees", "backup unreadable"])
def test_a_change_without_proof_is_refused(changed, case):
    backup = None
    if case == "not our advice":
        changed.settings = {"autoCompactWindow": 250_000}
    elif case == "no change":
        changed.sizes = history(old=267_000)
    elif case == "claude code did it itself":
        changed.settings, changed.sizes = {"autoCompactWindow": 400_000}, history(old=967_000, new=367_000)
    else:
        backup = changed.backup
        backup.write_text("{" if case == "backup unreadable" else json.dumps({"env": {ec.ENV_NAME: "800000"}}))
    result = ec.record(measure, backup, confirmed=True)
    assert not result["ok"] and result["error"] and not changed.file.exists()


def test_a_backup_that_agrees_is_kept_as_extra_proof(changed):
    proof = ec.record(measure, changed.backup)["receipt"]["proof"]
    assert len(proof["backup_sha256"]) == 64 and proof["median_before"] == 467_005


def test_the_preview_shows_what_the_booking_books(ledger, monkeypatch):
    ledger.add(LONG)
    ledger.add(SHORT)
    shown = advice.preview_usd(measure, {})
    assert ledger.rows() == []
    ledger.book()
    assert shown == pytest.approx(sum(value for _, value in ledger.rows()), abs=1e-5)


def test_the_command_needs_no_window_typed_in(changed, capsys):
    assert advice.main(measure, ["--record-earlier"]) == 0
    text = capsys.readouterr().out
    assert "from 500,000 to 300,000" in text and "$12.50" in text and "Nothing is recorded yet" in text
    assert advice.main(measure, ["--record-earlier", "a", "b"]) == 2 and not changed.file.exists()
