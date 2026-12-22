"""Integration-review regressions for the cache-lifetime lever.

KNOWN-BAD CONTROL: every defect here has a test that failed before its fix.
Synthetic fixtures only.
"""
from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from tests.test_cache_ttl_launch_delivery import _train_bounded_cohorts, cohorts, lever_savings, measure  # noqa: F401

MODEL = "claude-sonnet-4-6"


def _turn(at, *, write, read):
    return {"timestamp": at.isoformat(), "model": MODEL, "input_tokens": 20, "output_tokens": 50,
            "cache_creation_5m": write, "cache_read": read}


def test_rebuild_after_a_pause_is_priced_as_the_read_it_replaced(measure):  # noqa: F811
    """With a 1-hour lifetime the paused prefix would have been read, not written for 1 hour."""
    t0 = datetime.now(timezone.utc) - timedelta(hours=1)
    turns = [_turn(t0, write=100_000, read=0),
             _turn(t0 + timedelta(minutes=10), write=100_000, read=0)]
    tiers = lever_savings._tier_data(measure)
    res = lever_savings._score_ttl_policy_turns(measure, turns, tiers, policy_kind="cohort_5m")

    card = lever_savings._card_for(measure, MODEL, tiers, 100_000, as_of=lever_savings._utc_naive(t0.isoformat()))
    paid = 2 * card["cache_write"]
    would_have_paid = card["cache_write_1h"] + card["cache_read"]
    assert res["net_usd"] == pytest.approx((would_have_paid - paid) * 100_000 / 1e6)
    assert res["net_usd"] < 0


def test_no_launch_is_claimed_where_five_minutes_is_already_the_default(tmp_path: Path):
    """API billing defaults to 5 minutes: setting 5 minutes changes nothing and saves nothing."""
    import cache_ttl_launch as launch

    snap = tmp_path / "snap"
    _train_bounded_cohorts(snap)
    res = launch.prepare_launch_env(
        cohort="bounded_automated_job", snapshot_dir=snap, base_env={cohorts.ENV_KILL_SWITCH: "1"},
        launch_surface="scheduled_job", session_id="api-session", billing_mode="api",
    )
    assert res["applied"] is False and res["env_updates"] == {}
    assert launch.verify_session_launch_applied(snap, "api-session") is None


@pytest.mark.parametrize("extra,left", [(["--help"], 1), (["--hepl"], 1), ([], 0), (["--json"], 0)])
def test_asking_the_purge_command_for_help_deletes_nothing(tmp_path: Path, extra, left):
    """The real command in an empty home: only a well-formed purge may delete rows."""
    (tmp_path / ".claude").mkdir()
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE", "TOKEN_OPTIMIZER", "CODEX"))}
    env.update(HOME=str(tmp_path), USERPROFILE=str(tmp_path))
    script = Path(__file__).resolve().parents[1] / "skills/token-optimizer/scripts/measure.py"

    def run(*args):
        return subprocess.run([sys.executable, str(script), "cohort-purge-unapplied", *args], env=env,
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=300)

    assert run().returncode == 0  # creates the database
    db, = (tmp_path / ".claude").rglob("trends.db")
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("INSERT INTO savings_events (timestamp, event_type, tokens_saved, cost_saved_usd, detail)"
                     " VALUES (?, 'cache_ttl_policy_estimated', 10, 0.1, ?)",
                     (datetime.now().isoformat(), '{"sub_lever": "main_5m"}'))
        conn.commit()
    done = run(*extra)
    with closing(sqlite3.connect(db)) as conn:
        kept = conn.execute("SELECT COUNT(*) FROM savings_events").fetchone()[0]
    assert kept == left, done.stdout + done.stderr


@pytest.mark.parametrize("drops_first", [False, True])
def test_a_losing_5m_session_shuts_the_cohort_off_also_after_it_went_back_to_probing(tmp_path, drops_first):
    """A 5-minute session can end long after its cohort dropped to PROBING_1H. Its loss must still count."""
    import cache_ttl_cohorts as cohorts
    def done(n, end, ttl="1h", writes=100_000, lost=0):
        return cohorts.record_segment_observation(
            tmp_path, session_id="s%d" % n, segment_index=0, cohort="tool_heavy_burst", chosen_ttl=ttl, segment_end_ts=end,
            discounted_writes=writes, extra_lost_reads=lost, at_risk_context=1000, paused_5_60=False, now=end + 3601)
    for n in range(5):
        assert done(n, 1000.0 + n)["recorded"]
    assert done(5, 2000.0)["cohort_state"] == "ACTIVE_5M"
    if drops_first:
        assert done(6, 3000.0, writes=0, lost=2_000_000)["cohort_state"] == "PROBING_1H"
    assert done(7, 4000.0, "5m", writes=0, lost=50_000).get("cohort_state") == "SHUTOFF"
    assert done(8, 5000.0)["recorded"]                    # and the queue behind it keeps moving
