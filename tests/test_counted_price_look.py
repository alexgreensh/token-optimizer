"""Savings counted before their model had a price get it later, once per price list (5.13.89).

5.13.88 had no card for Opus 5.6. Its rows were stored as done with 0 dollars, and a
finished session was never looked at again, so the price would never have reached them.
"""
import json
import os
import sqlite3
import subprocess
import sys
from datetime import timedelta

import pytest

from test_counted_cumulative import SCRIPTS, SID, _add_event, _db, _local_iso, _transcript, m  # noqa: F401

NEW = "claude-opus-5-6"
SECOND = "beef0000-1111-2222-3333-444455556666"


UNPRICED = [f"{part}_unpriced_{sign}_tokens" for part in ("oneshot", "reread") for sign in ("credit", "debit")]


class Ledger:
    """One finished session on a model without a card, counted by the old version."""

    def __init__(self, m, tmp_path, monkeypatch, model=NEW):
        self.m, self.tmp, self.patch = m, tmp_path, monkeypatch
        self.cards = m.PRICING_TIERS[m._load_pricing_tier()]["claude_models"]
        self.card = self.cards["opus_5_6"]
        monkeypatch.delitem(self.cards, "opus_5_6")
        self.db = _db(m, tmp_path, monkeypatch)
        self.path, self.start = _transcript(m, tmp_path, monkeypatch, n_turns=5, model=model)
        _add_event(self.db, "tool_archive", 10_000, _local_iso(self.start + timedelta(seconds=30)))
        self.conn = sqlite3.connect(str(self.db))
        self.walked = []
        real = m._counted_walk_transcript
        monkeypatch.setattr(m, "_counted_walk_transcript", lambda path: self.walked.append(path.stem) or real(path))
        self.collect()
        self.forget()

    def forget(self):
        """The old version left no note about its price list."""
        for key, row in self.rows().items():
            row["detail"].pop("price_list", None)
            self.conn.execute("UPDATE counted_reread SET pricing_detail=? WHERE event_key=?", (json.dumps(row["detail"]), key))
        self.conn.commit()

    def collect(self, **limits):
        self.walked.clear()
        return self.m._update_counted_cumulative(self.conn, quiet=True, **limits)

    def price_arrives(self):
        self.patch.setitem(self.cards, "opus_5_6", self.card)

    def rows(self):
        names = ("key", "tokens", "first", "again_tokens", "again", "turns", "detail")
        out = {}
        for row in self.conn.execute("SELECT event_key, tokens, oneshot_usd, reread_tokens, reread_usd, turns_counted, pricing_detail FROM counted_reread"):
            out[row[0]] = dict(zip(names, row), detail=json.loads(row[6]))
        return out

    def row(self):
        (row,) = self.rows().values()
        return row


@pytest.fixture()
def old(m, tmp_path, monkeypatch):  # noqa: F811
    ledger = Ledger(m, tmp_path, monkeypatch)
    row = ledger.row()
    assert (row["first"], row["again"], row["again_tokens"]) == (0, 0, 30_000)
    yield ledger
    ledger.conn.close()


def test_a_finished_session_gets_its_price_when_the_card_arrives(old):
    before = old.row()
    old.price_arrives()
    stats = old.collect()
    after = old.row()
    assert stats["pending_sessions"] == 0 and after["first"] > 0
    assert after["again"] == pytest.approx(30_000 * old.card["cache_read"] / 1e6)
    assert any(before["detail"].get(key) for key in UNPRICED), "the test starts with a price"
    assert not any(after["detail"][key] for key in UNPRICED) and not after["detail"].get("refresh_incomplete")
    assert [after[k] for k in ("tokens", "again_tokens", "turns")] == [before[k] for k in ("tokens", "again_tokens", "turns")]


def test_the_second_collect_reads_nothing(old):
    old.price_arrives()
    old.collect()
    assert old.walked == [SID]
    assert old.collect()["sessions_walked"] == 0 and old.walked == []


def test_a_row_whose_model_stays_unknown_is_looked_at_once(m, tmp_path, monkeypatch):  # noqa: F811
    ledger = Ledger(m, tmp_path, monkeypatch, model="some-unknown-model")
    before = ledger.row()
    ledger.price_arrives()
    ledger.collect()
    assert ledger.walked == [SID]
    ledger.collect()
    assert ledger.walked == []
    after = ledger.row()
    assert {k: v for k, v in after.items() if k != "detail"} == {k: v for k, v in before.items() if k != "detail"}
    ledger.conn.close()


def test_a_changed_card_is_a_new_look_and_the_same_cards_are_not(old):
    old.collect()  # still no price: today's cards are noted
    assert old.walked == [SID]
    old.collect()
    assert old.walked == []
    old.price_arrives()
    old.collect()
    assert old.walked == [SID] and old.row()["first"] > 0


def test_a_new_row_without_a_price_is_not_read_twice(old):
    """The first count notes the price list too, not only the later look."""
    old.conn.execute("DELETE FROM counted_reread")
    old.collect()
    assert old.walked == [SID]
    old.collect()
    assert old.walked == []


def test_a_row_with_a_price_is_left_alone(old):
    """Neither read for its own sake nor rewritten beside one that needs a price."""
    _add_event(old.db, "tool_archive", 7_000, _local_iso(old.start + timedelta(seconds=90)))
    old.price_arrives()
    old.collect()
    priced, waiting = sorted(old.rows())
    kept = old.rows()[priced]
    detail = dict(old.rows()[waiting]["detail"], oneshot_unpriced_credit_tokens=7_000)
    detail.pop("price_list", None)
    old.conn.execute("UPDATE counted_reread SET oneshot_usd=0, pricing_detail=? WHERE event_key=?", (json.dumps(detail), waiting))
    old.conn.execute("UPDATE counted_reread SET oneshot_usd=123 WHERE event_key=?", (priced,))
    old.collect()
    assert old.walked == [SID]
    assert old.rows()[waiting]["first"] > 0
    assert old.rows()[priced] == dict(kept, first=123)
    old.patch.setitem(old.cards, "opus_5_6", dict(old.card, input=99.0))
    old.collect()
    assert old.walked == []


def test_a_transcript_that_is_gone_keeps_the_row_and_is_not_searched_for_ever(old):
    before = old.row()
    old.path.unlink()
    old.price_arrives()
    for _ in range(2):
        assert old.collect()["sessions_walked"] == 0
        assert old.walked == []
    after = old.row()
    assert [after[k] for k in ("tokens", "first", "again_tokens", "again", "turns")] == [before[k] for k in ("tokens", "first", "again_tokens", "again", "turns")]


def test_an_unreadable_transcript_keeps_the_row_and_is_tried_once(old):
    before, tried = old.row(), []
    def broken(path, *_):
        tried.append(path)
        raise OSError("unreadable")
    old.patch.setattr(old.m, "_counted_file_proof", broken)
    old.price_arrives()
    old.collect()
    old.collect()
    after = old.row()
    assert len(tried) == 1
    assert after["detail"].pop("price_list") and after == before


def test_other_counts_are_never_taken_over_with_the_price(old):
    before = old.row()
    real = old.m._counted_score_detail
    old.patch.setattr(old.m, "_counted_score_detail", lambda *a, **k: dict(real(*a, **k), reread_tokens=20_000))
    old.price_arrives()
    old.collect()
    after = old.row()
    assert after["detail"].pop("price_list") and after == before


def test_the_newest_work_comes_before_old_prices(old):
    """A pass is limited: a session that is new must not wait behind old rows."""
    path, start = _transcript(old.m, old.tmp, old.patch, sid=SECOND, n_turns=5, model="claude-opus-5")
    _add_event(old.db, "tool_archive", 5_000, _local_iso(start + timedelta(seconds=30)), sid=SECOND)
    os.utime(path, (1_700_000_000, 1_700_000_000))  # older than the row that only wants a price
    old.price_arrives()
    assert old.collect(max_sessions=1)["pending_sessions"] == 1
    assert old.walked == [SECOND]
    assert old.collect(max_sessions=1)["pending_sessions"] == 0
    assert old.walked == [SID]


def test_open_looks_do_not_make_a_finished_total_look_unfinished(old):
    """The page and the since-install line must not say "still counting" for a few cents."""
    from _measure import counted_closes, savings_story
    old.collect()
    old.forget()
    old.price_arrives()
    summary = old.m._counted_cumulative_summary(days=30)
    assert summary["available"] and not summary.get("remeasuring_sessions")
    rows, *_ = counted_closes.selected_rows(old.m, old.conn)
    assert rows and not counted_closes.awaiting_rescore(old.m, rows)
    finished = {"session_effect": {"available": True, "overhead": {"pending_sessions": 0}}, "counted_period": summary}
    assert savings_story.costs_pending(finished)["costs_pending"] is False
    assert old.collect()["sessions_walked"] == 1  # the look was open all the time


NOTE = """
import sys; sys.path.insert(0, sys.argv[1]); sys.dont_write_bytecode = True
import measure as m
from _measure import counted_pricing_v5 as pricing
for name, tier in m.PRICING_TIERS.items(): print(name, pricing.price_list(tier, *(getattr(m, table) for table in pricing.PRICE_TABLES)))
"""


def test_the_note_takes_every_real_price_table(m, tmp_path):  # noqa: F811
    """The same tables give the same note in every process; other keys than text do not stop it."""
    seen = []
    for seed in ("1", "2"):
        env = dict(os.environ, PYTHONHASHSEED=seed, TOKEN_OPTIMIZER_SNAPSHOT_DIR=str(tmp_path / seed))
        out = subprocess.run([sys.executable, "-c", NOTE, str(SCRIPTS)], env=env, capture_output=True, text=True, timeout=120)
        assert out.returncode == 0, out.stderr[-500:]
        seen.append(dict(line.split() for line in out.stdout.splitlines()))
    assert seen[0] == seen[1] and set(seen[0]) == set(m.PRICING_TIERS)
    assert seen[0]["anthropic"] != seen[0]["vertex-regional"]  # ten percent dearer
    assert m._counted_pricing_v5.price_list({("a", 1): 1, "b": 2, 3: None})
