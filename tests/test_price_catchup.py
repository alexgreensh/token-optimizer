"""The page build gives every row without a price its dollars, without anybody doing anything (5.13.89).

Collecting has seconds and takes the sessions that grow first, so on a busy machine the
rows counted before their model had a card never had a turn, and the page said nothing.
"""
import os
from datetime import timedelta
from types import SimpleNamespace

import pytest

from test_counted_cumulative import SID, _add_event, _local_iso, _transcript, m  # noqa: F401
from test_counted_price_look import SECOND, UNPRICED, Ledger

THIRD = "beef0000-1111-2222-3333-555555555555"


class Page(Ledger):
    def build(self, name="generate_dashboard", brisk=False):
        """What a report does before it reads a total."""
        from _measure import limit_units, report_work
        self.walked.clear()
        with self.patch.context() as patch:
            patch.setattr(report_work, "building", lambda: name)
            patch.setattr(report_work, "current", lambda: SimpleNamespace(brisk=brisk))
            limit_units.reconcile_pending(self.m, self.conn)
        return self.walked

    def pending(self):
        from _measure import limit_units
        return limit_units.open_archives(self.conn, "")

    def another(self, sid, mtime):
        """One more finished session on the model without a card."""
        path, start = _transcript(self.m, self.tmp, self.patch, sid=sid, n_turns=5, model="claude-opus-5-6")
        _add_event(self.db, "tool_archive", 5_000, _local_iso(start + timedelta(seconds=30)), sid=sid)
        self.collect()
        self.forget()
        os.utime(path, (mtime, mtime))
        self.conn.execute("UPDATE counted_reread SET transcript_mtime=? WHERE session_uuid=?", (mtime, sid))
        self.conn.commit()

    def large(self, slice_bytes):
        """Every transcript counts as a very large one, read a slice at a time."""
        from _measure import transcript_stream
        self.patch.setattr(transcript_stream, "LARGE_BYTES", 1)
        self.patch.setattr(transcript_stream, "PASS_BYTES", slice_bytes)
        return transcript_stream


@pytest.fixture()
def page(m, tmp_path, monkeypatch):  # noqa: F811
    ledger = Page(m, tmp_path, monkeypatch)
    assert ledger.row()["first"] == 0
    yield ledger
    ledger.conn.close()


def unpriced(row):
    return any(row["detail"].get(key) for key in UNPRICED)


def test_one_build_prices_every_waiting_session_the_newest_first(page):
    page.another(SECOND, 1_700_000_000)
    page.another(THIRD, 1_600_000_000)
    before = page.rows()
    page.price_arrives()
    assert page.build() == [SID, SECOND, THIRD]
    after = page.rows()
    assert after.keys() == before.keys() and not any(map(unpriced, after.values()))
    for key, row in after.items():
        assert row["first"] > 0 and row["again"] > 0
        assert [row[k] for k in ("tokens", "again_tokens", "turns")] == [before[key][k] for k in ("tokens", "again_tokens", "turns")]


def test_a_second_build_reads_nothing_and_changes_nothing(page):
    page.price_arrives()
    page.build()
    after = page.rows()
    assert page.build() == [] and page.rows() == after


def test_the_next_unknown_model_gets_the_same_look(page):
    assert page.build() == [SID] and unpriced(page.row())  # today's cards do not know it
    assert page.build() == []
    page.price_arrives()
    assert page.build() == [SID] and not unpriced(page.row())


def test_the_page_says_pending_until_the_look_is_done(page):
    from _measure import savings_story
    page.price_arrives()
    assert page.pending() == 1
    assert savings_story.costs_pending({"archive_open_sessions": page.pending()})["costs_pending"] is True
    page.build()
    assert page.pending() == 0


@pytest.mark.parametrize("name", ["collect_sessions", "_run_session_end_flush_worker", None])
def test_hooks_and_collecting_do_not_start_the_look(page, name):
    page.price_arrives()
    assert page.build(name) == [] and page.pending() == 1


def test_work_that_wants_no_price_stays_with_collecting(page):
    path, start = _transcript(page.m, page.tmp, page.patch, sid=SECOND, n_turns=5)
    _add_event(page.db, "tool_archive", 5_000, _local_iso(start + timedelta(seconds=30)), sid=SECOND)
    page.price_arrives()
    assert page.build() == [SID]


def test_a_very_large_transcript_is_read_to_its_end(page):
    page.large(page.path.stat().st_size // 4)
    page.price_arrives()
    page.collect()
    assert unpriced(page.row()) and page.pending() == 1, "one slice is not all of it, so it stays open"
    page.build()
    assert not unpriced(page.row()) and page.pending() == 0


def test_a_record_nobody_can_read_does_not_hold_the_build(page):
    stream = page.large(10**6)
    page.patch.setattr(stream, "LINE_BYTES", 50)
    slices, real = [], stream.records
    page.patch.setattr(stream, "records", lambda *a, **k: slices.append(1) or real(*a, **k))
    page.price_arrives()
    page.build()
    assert len(slices) < 8 and page.pending() == 0
    assert page.build() == []


def test_a_person_who_waits_is_not_held_and_the_row_stays_open(page):
    from _measure import price_catchup
    # Below zero, not zero: the clock of Windows stands still for 16 ms, so zero seconds would not be over yet.
    page.patch.setattr(price_catchup, "WAITED_SECONDS", -1)
    page.price_arrives()
    assert page.build(brisk=True) == [] and page.pending() == 1
    assert page.build() == [SID] and page.pending() == 0


def test_a_session_without_a_transcript_does_not_wait_for_ever(page):
    before = page.row()
    page.path.unlink()
    page.price_arrives()
    assert page.pending() == 1
    page.build()
    after = page.row()
    assert page.pending() == 0 and [after[k] for k in ("tokens", "first", "again")] == [before[k] for k in ("tokens", "first", "again")]


def test_a_row_in_no_total_is_not_pending_and_gets_its_price_when_it_counts_again(page):
    event = page.conn.execute("SELECT * FROM savings_events").fetchone()
    page.price_arrives()
    page.conn.execute("DELETE FROM savings_events")
    page.conn.commit()
    assert page.pending() == 0 and page.build() == []
    page.conn.execute("INSERT INTO savings_events VALUES (%s)" % ",".join("?" * len(event)), event)
    page.conn.commit()
    assert page.pending() == 1
    assert page.build() == [SID] and not unpriced(page.row())
