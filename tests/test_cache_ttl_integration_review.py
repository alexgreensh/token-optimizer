"""Integration-review regressions for the cache-lifetime lever.

KNOWN-BAD CONTROL: every test here fails on aab816e1 and passes after the fix.
Synthetic fixtures only.
"""
from __future__ import annotations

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
