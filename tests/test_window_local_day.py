"""Window edges are local days: a UTC instant is never read as its UTC date."""
import os
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "token-optimizer" / "scripts"))

import pytest  # noqa: E402
from _measure import baseline_provenance as bp  # noqa: E402

F = SimpleNamespace(datetime=datetime, timedelta=timedelta, timezone=timezone)


@pytest.fixture
def tz(monkeypatch):
    if not hasattr(time, "tzset"):
        pytest.skip("no tzset on this platform")
    old = os.environ.get("TZ")

    def use(name):
        os.environ["TZ"] = name
        time.tzset()
    yield use
    if old is None:
        os.environ.pop("TZ", None)
    else:
        os.environ["TZ"] = old
    time.tzset()


# Local day worked out by hand: POSIX signs are inverted, EST5 is UTC-5 and XXX-3 is UTC+3.
@pytest.mark.parametrize("zone,instant,label,first", [
    ("EST5", "2026-12-01T02:00:00+00:00", "2026-11", "2026-12-01"),   # Nov 30 21:00 local: still in the baseline
    ("EST5", "2026-12-01T05:00:00+00:00", "2026-11", None),           # Dec 1 00:00 local
    ("XXX-3", "2026-11-30T22:00:00+00:00", "2026-11", None),          # Dec 1 01:00 local: already past it
    ("XXX-3", "2026-11-30T20:59:00+00:00", "2026-11", "2026-12-01"),  # Nov 30 23:59 local
    # DST: New York leaves EDT on 2026-11-01 (02:00), and enters it on 2026-03-08.
    ("America/New_York", "2026-11-02T04:30:00+00:00", "x (2026-10-02 to 2026-11-01)", "2026-11-02"),  # Nov 1 23:30 EST
    ("America/New_York", "2026-03-08T04:30:00+00:00", "x (2026-02-06 to 2026-03-07)", "2026-03-08"),  # Mar 7 23:30 EST
    ("America/New_York", "2026-03-09T03:30:00+00:00", "x (2026-02-07 to 2026-03-08)", "2026-03-09"),  # Mar 8 23:30 EDT
])
def test_an_instant_is_cut_on_its_local_day(tz, zone, instant, label, first):
    tz(zone)
    assert bp.start_after_baseline(F, label, instant) == first


def test_the_clipped_window_opens_at_local_midnight_across_dst(tz):
    tz("America/New_York")
    start = datetime(2026, 3, 7, 12, tzinfo=timezone.utc)
    end = datetime(2026, 3, 12, tzinfo=timezone.utc)
    # Mar 8 00:00 is still EST (05:00 UTC); Mar 9 00:00 is EDT (04:00 UTC).
    assert bp.clip_window(F, (start, end), "2026-03-08")[0] == datetime(2026, 3, 8, 5, tzinfo=timezone.utc)
    assert bp.clip_window(F, (start, end), "2026-03-09")[0] == datetime(2026, 3, 9, 4, tzinfo=timezone.utc)
