"""The counting pass has a time limit, and every pass moves at least one session forward.

Preparing the pass looks at every stored row and file. On a long history that alone can take
longer than the limit, and then no pass would ever have read a session.
"""
import os
import sqlite3
import time
from datetime import timedelta

import pytest

from test_counted_cumulative import _add_event, _db, _local_iso, _transcript, m  # noqa: F401

SIDS = [f"beef000{n}-1111-2222-3333-444455556666" for n in range(3)]


class Pass:
    """Three finished sessions nobody has counted, and a clock that preparing and reading move on."""

    def __init__(self, m, tmp_path, monkeypatch):  # noqa: F811
        self.m, self.ahead, self.preparing, self.reading, self.busy = m, 0.0, 0.0, 0.0, None
        self.read = []
        db = _db(m, tmp_path, monkeypatch)
        for n, sid in enumerate(SIDS):
            path, start = _transcript(m, tmp_path, monkeypatch, sid=sid, n_turns=5)
            _add_event(db, "tool_archive", 10_000, _local_iso(start + timedelta(seconds=30)), sid=sid)
            os.utime(path, (1_700_000_000 + n,) * 2)  # the last one is the freshest and comes first
        self.conn = sqlite3.connect(str(db))
        events, walk = m._counted_candidate_events, m._counted_walk_transcript

        def prepare(*args):
            self.ahead += self.preparing
            return events(*args)

        def read(path):
            self.ahead += self.reading
            if path.stem == self.busy:
                raise OSError("transcript changed while scoring")
            self.read.append(path.stem)
            return walk(path)

        monkeypatch.setattr(m, "_counted_candidate_events", prepare)
        monkeypatch.setattr(m, "_counted_walk_transcript", read)
        monkeypatch.setattr(m, "time", self)

    def __getattr__(self, name):
        return getattr(time, name)

    def monotonic(self):
        return time.monotonic() + self.ahead

    def run(self, **limits):
        self.read.clear()
        stats = self.m._update_counted_cumulative(self.conn, quiet=True, **limits)
        return list(self.read), stats["pending_sessions"]

    def counted(self):
        return {row[0] for row in self.conn.execute("SELECT session_uuid FROM counted_reread WHERE reread_usd > 0")}


@pytest.fixture()
def counting(m, tmp_path, monkeypatch):  # noqa: F811
    one = Pass(m, tmp_path, monkeypatch)
    yield one
    one.conn.close()


def test_a_slow_preparation_still_counts_one_session_per_pass(counting):
    counting.preparing = 10  # the limit is 6 seconds
    assert [counting.run() for _ in SIDS] == [([SIDS[2]], 2), ([SIDS[1]], 1), ([SIDS[0]], 0)]
    assert counting.counted() == set(SIDS)
    assert counting.run() == ([], 0)


def test_a_session_being_written_does_not_take_the_turn(counting):
    counting.preparing, counting.busy = 10, SIDS[2]
    assert counting.run()[0] == [SIDS[1]]
    assert counting.run()[0] == [SIDS[0]]
    counting.busy = None
    os.utime(counting.m.CLAUDE_DIR / "projects" / "-Users-owner" / f"{SIDS[2]}.jsonl", (1_700_000_100,) * 2)
    assert counting.run()[0] == [SIDS[2]]
    assert counting.counted() == set(SIDS)


def test_the_limit_still_ends_a_pass(counting):
    counting.reading = 4
    assert counting.run() == ([SIDS[2], SIDS[1]], 1)


def test_a_quick_pass_counts_everything(counting):
    assert counting.run() == (SIDS[::-1], 0)


@pytest.mark.parametrize("limits", [{"max_sessions": 0}, {"deadline_seconds": 0}])
def test_a_pass_told_to_read_nothing_reads_nothing(counting, limits):
    assert counting.run(**limits) == ([], 3)
