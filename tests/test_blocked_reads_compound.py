"""A read that was blocked stays out of every later request, and every place that shows a saving says the same amount.

End to end: the booking the hooks use, a made-up session file, the normal collect and dashboard build.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from functools import partial
import json
import sqlite3
import sys

import pytest

from test_every_saving_reaches_the_total import MODEL, SCRIPTS, amounts, facade, measure, write  # noqa: F401

sys.path.insert(0, str(SCRIPTS))
import delta_serve  # noqa: E402
import read_cache  # noqa: E402

SID = "3f0c1a52-7d1e-4b7a-9c55-0a1b2c3d4e5f"
READ, FIVE, HOUR = 0.20, 5.0, 8.0  # Opus 5.6, dollars per million


def request(name, at, *, read=0, five=0, hour=0):
    return {"type": "assistant", "timestamp": at.isoformat(), "message": {
        "id": name, "model": MODEL, "content": [{"type": "text", "text": "ok"}],
        "usage": {"input_tokens": 10, "output_tokens": 20, "cache_read_input_tokens": read,
                  "cache_creation_input_tokens": five + hour,
                  "cache_creation": {"ephemeral_5m_input_tokens": five, "ephemeral_1h_input_tokens": hour}}}}


@pytest.fixture
def log(facade, monkeypatch):  # noqa: F811
    """The booking the read hooks use, on this test's own database."""
    facade._init_trends_db().close()
    monkeypatch.setattr(read_cache, "TRENDS_DB", facade.TRENDS_DB)
    return read_cache._log_savings_event


def build(facade, home, rows):  # noqa: F811
    """Request rows start two seconds from now: after the event, however slow the run is."""
    start = datetime.now(timezone.utc) + timedelta(seconds=2)
    before = request("m0", start - timedelta(hours=1), read=100_000, five=300)
    write(home, SID, [before] + [
        dict(row, timestamp=(start + timedelta(seconds=i)).isoformat()) for i, row in enumerate(rows)])
    first, second = amounts(facade), amounts(facade)
    assert first == second, "building the page again adds nothing"
    return first


NOW = datetime.now(timezone.utc)
AFTER = [request("m1", NOW, read=100_000, five=5_000), request("m2", NOW, read=105_000, five=300),
         request("m3", NOW, read=105_300, five=300), request("m4", NOW, hour=1_100_000)]
COMPACTION = [{"type": "system", "subtype": "compact_boundary", "content": "Conversation compacted"}]
LATER = [request("m5", NOW, read=30_000, five=300), request("m6", NOW, read=30_300, five=300)]


@pytest.mark.parametrize("rows", [AFTER, AFTER + COMPACTION + LATER], ids=["to the end", "to the compaction"])
@pytest.mark.parametrize("kind", ["contextignore_block", "redundant_block", "structure_map", "big_read_preview"])
def test_a_million_tokens_are_the_same_dollars_everywhere(facade, log, tmp_path, kind, rows):  # noqa: F811
    """Written for five minutes, read twice, written again for an hour: 5 + 2 x 0.20 + 8 dollars."""
    dollars = FIVE + 2 * READ + HOUR
    assert dollars == pytest.approx(13.40)
    # As the hooks book them: these two leave a copy in the other ledger, the blocked reads do not.
    copy = (1_000_100, 100, "Read:made-up.py") if kind in ("structure_map", "big_read_preview") else None
    assert log(kind, 1_000_000, SID, "made-up.py", compression=copy)
    month, since = build(facade, tmp_path, rows)
    assert month == pytest.approx(dollars, abs=1e-3)
    assert since == pytest.approx(dollars, abs=0.0051)
    conn = sqlite3.connect(facade.TRENDS_DB)
    kept = conn.execute("SELECT oneshot_usd, reread_usd FROM counted_reread").fetchall()
    conn.close()
    assert len(kept) == 1 and sum(kept[0]) == pytest.approx(dollars, abs=1e-3), "one counted row, not one per ledger"
    data = facade._dashboard_savings_data(days=30)
    row = data["by_category"][kind]
    assert row["events"] == 1 and row["tokens_saved"] == 1_000_000
    assert data["action_savings"]["net_total_usd"] == pytest.approx(dollars, abs=1e-3)


@pytest.mark.parametrize("retried", [False, True])
def test_a_retry_after_a_block_costs_the_file_and_the_reply(facade, log, tmp_path, retried):  # noqa: F811
    """10,000 tokens blocked by a reply of 100. A full retry pays for both, once."""
    assert log("redundant_block", 9_900, SID, "made-up.py:redundant_read_2")
    if retried:
        for _ in range(2):  # two confirmations of the same retry
            delta_serve.reconcile(json.dumps(["redundant_block", 9_900, 100]), "made-up.py", SID,
                                  partial(log, receipt="the-same-retry"))
    month, _since = build(facade, tmp_path, [request("m1", NOW, read=100_000, hour=20_000)] + [
        request(f"r{i}", NOW, read=120_000 + 100 * i, hour=100) for i in range(25)])
    each = (HOUR + 25 * READ) / 1e6
    assert month == pytest.approx((-100 if retried else 9_900) * each, abs=1e-4)
