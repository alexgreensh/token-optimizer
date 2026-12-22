"""Names-only skill lists stay off unless the person asks.

In the skill-picking test Claude found the right skill 23 and 20 times out of 40 with names
only, against 39 and 40 with the full list. KNOWN-BAD CONTROL: the first two tests fail on
e98c5397, where the daily run shortened the list by itself. Synthetic fixtures only.
"""
import json

import pytest

from tests.test_skill_listing_delivery import _make_env, slp
from tests.test_skill_listing_integration_review import DESC, OWNED, RAW, _listing, _turn, ledger

pytestmark = pytest.mark.usefixtures("aged_by_mtime")


@pytest.fixture
def setup(tmp_path, monkeypatch):
    env = _make_env(tmp_path, monkeypatch, raw_settings=RAW)
    monkeypatch.delenv(slp.ENV_OPT_OUT_VAR)
    conn = env["measure"]._init_trends_db()
    ledger.record_session(env["measure"], conn, session_uuid="before", turns=[_turn(30, first=True), _turn(29)],
                          transcript_records=[_listing(31, full=OWNED)])
    conn.close()
    return env


def _short(env):
    overrides = json.loads(env["user_settings"].read_text(encoding="utf-8")).get("skillOverrides", {})
    return sorted(k for k, v in overrides.items() if v == "name-only")


def test_the_daily_run_leaves_the_skill_list_alone(setup):
    before = setup["user_settings"].read_bytes()
    res = slp.maybe_daily_apply(setup["measure"], cwd=setup["work_dir"])
    assert setup["user_settings"].read_bytes() == before
    assert res["reason"] == "default_off" and not res.get("changed")
    assert not slp.policy_path(setup["snap_dir"]).exists()


@pytest.mark.parametrize("path", ["session start", "daily run"])
def test_a_list_an_earlier_version_shortened_is_restored(setup, monkeypatch, path):
    before = setup["user_settings"].read_bytes()
    monkeypatch.setenv(slp.ENV_OPT_OUT_VAR, "1")
    slp.maybe_daily_apply(setup["measure"], cwd=setup["work_dir"])
    assert _short(setup) == list(OWNED)
    monkeypatch.delenv(slp.ENV_OPT_OUT_VAR)            # the new version, nothing chosen by the person
    if path == "session start":
        slp.session_start_observe({"session_id": "s1"}, setup["snap_dir"], facade=setup["measure"])
    else:
        slp.maybe_daily_apply(setup["measure"], cwd=setup["work_dir"])
    assert setup["user_settings"].read_bytes() == before


def test_a_person_who_asks_for_it_keeps_it(setup, capsys):
    from skill_listing_apply import cli_main
    assert cli_main(setup["measure"], ["apply"]) == 0
    assert "half as often" in capsys.readouterr().out
    assert _short(setup) == list(OWNED)
    slp.session_start_observe({"session_id": "s1"}, setup["snap_dir"], facade=setup["measure"])
    slp.maybe_daily_apply(setup["measure"], cwd=setup["work_dir"])
    assert _short(setup) == list(OWNED)
    assert cli_main(setup["measure"], ["revert"]) == 0
    slp.maybe_daily_apply(setup["measure"], cwd=setup["work_dir"])
    assert _short(setup) == []
