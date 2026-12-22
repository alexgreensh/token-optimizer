"""Integration-review regressions for the skill-listing lever.

KNOWN-BAD CONTROL: every test here fails on d74b9e8b and passes after the fix.
Synthetic fixtures only.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json

import pytest

from tests.test_skill_listing_delivery import _make_env, slp, skill_listing_savings as ledger

pytestmark = pytest.mark.usefixtures("aged_by_mtime")

RAW = '{\n  "theme": "dark",\n  "skillOverrides": {\n    "user-pinned-workflow": "on"\n  }\n}\n'
OWNED = ("legacy-invoice-formatter", "quarterly-chart-renderer")
DESC = "Turns quarterly financial workbooks into formatted executive charts and presentation summaries for the board."
MODEL = "claude-sonnet-4-5-20250929"


def _ts(minutes_ago):
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat()


def _turn(minutes_ago, *, first=False):
    return {"timestamp": _ts(minutes_ago), "model": MODEL, "input_tokens": 10, "output_tokens": 10,
            "cache_creation": 10000 if first else 0, "cache_creation_1h": 10000 if first else 0,
            "cache_read": 0 if first else 10000}


def _listing(minutes_ago, full=(), short=()):
    lines = [f"- {n}: {DESC}" for n in full] + [f"- {n}" for n in short]
    return {"type": "attachment", "timestamp": _ts(minutes_ago),
            "attachment": {"type": "skill_listing", "isInitial": True, "content": "\n".join(lines)}}


@pytest.fixture
def lever(tmp_path, monkeypatch):
    env = _make_env(tmp_path, monkeypatch, raw_settings=RAW)
    conn = env["measure"]._init_trends_db()
    env["conn"] = conn

    def record(sid, turns, records):
        return ledger.record_session(env["measure"], conn, session_uuid=sid, turns=turns,
                                     transcript_records=records)

    env["record"] = record
    yield env
    conn.close()


def _start(env, sid):
    slp.session_start_observe({"session_id": sid}, env["snap_dir"], facade=env["measure"])


def test_smaller_listing_in_another_project_is_not_credited(lever):
    """Forty project-only skills missing from this session were never shortened by us."""
    turns = [_turn(30, first=True), _turn(29)]
    others = [f"project-only-skill-{i}" for i in range(40)]
    lever["record"]("before", turns, [_listing(31, full=OWNED + tuple(others))])
    assert slp.apply_policy(lever["measure"], automatic=False, cwd=lever["work_dir"])["owned_keys"] == list(OWNED)

    # The two owned skills still show full text here, so nothing we did had an effect.
    _start(lever, "unaffected")
    assert lever["record"]("unaffected", turns, [_listing(31, full=OWNED)])["inserted"] == 0

    # Shortened here: credit is exactly the two dropped descriptions, once per request.
    _start(lever, "affected")
    res = lever["record"]("affected", turns, [_listing(31, short=OWNED)])
    per_request = sum(slp.estimate_tokens_fast(f"- {n}: {DESC}") - slp.estimate_tokens_fast(f"- {n}") for n in OWNED)
    assert res["inserted"] == 1 and res["tokens_saved"] == 2 * per_request


def test_resumed_session_is_credited_once_across_policy_generations(lever):
    turns = [_turn(30, first=True), _turn(29)]
    lever["record"]("before", turns, [_listing(31, full=OWNED)])
    slp.apply_policy(lever["measure"], automatic=False, cwd=lever["work_dir"])
    _start(lever, "resumed")
    after = [_listing(31, short=OWNED)]
    assert lever["record"]("resumed", turns, after)["inserted"] == 1
    assert slp.record_recently_used_skills(lever["snap_dir"], [OWNED[0]])  # bumps the generation
    _start(lever, "resumed")
    lever["record"]("resumed", turns + [_turn(5)], after)
    count = lever["conn"].execute("SELECT COUNT(*) FROM savings_events WHERE event_type=? AND session_uuid='resumed'",
                                  (ledger.EVENT_OBSERVED,)).fetchone()[0]
    assert count == 1


def test_credit_stops_when_the_full_listing_returns_or_compaction_drops_it(lever):
    turns = [_turn(30, first=True), _turn(20), _turn(10)]
    lever["record"]("before", turns, [_listing(31, full=OWNED)])
    slp.apply_policy(lever["measure"], automatic=False, cwd=lever["work_dir"])
    per_request = sum(slp.estimate_tokens_fast(f"- {n}: {DESC}") - slp.estimate_tokens_fast(f"- {n}") for n in OWNED)
    boundary = {"type": "system", "subtype": "compact_boundary", "timestamp": _ts(15)}
    for sid, tail in (("full-again", [_listing(15, full=OWNED)]), ("dropped", [boundary])):
        _start(lever, sid)
        res = lever["record"](sid, turns, [_listing(31, short=OWNED)] + tail)
        assert res["tokens_saved"] == 2 * per_request, sid


def test_settings_file_created_during_apply_is_not_overwritten(lever):
    settings = lever["user_settings"]
    settings.unlink()
    theirs = '{"skillOverrides": {"my-own-skill": "off"}}\n'
    res = slp.apply_policy(lever["measure"], automatic=False, cwd=lever["work_dir"],
                           before_settings_write=lambda _doc: settings.write_text(theirs, encoding="utf-8"))
    assert settings.read_text(encoding="utf-8") == theirs
    assert res["changed"] is False


@pytest.mark.parametrize("crash_after_write", [False, True])
def test_interrupted_revert_is_finished_not_undone_by_the_daily_apply(lever, crash_after_write, monkeypatch):
    measure, settings, snap = lever["measure"], lever["user_settings"], lever["snap_dir"]
    old = datetime.now(timezone.utc) - timedelta(days=2)
    slp.apply_policy(measure, automatic=False, now=old, cwd=lever["work_dir"])
    assert set(OWNED) <= set(json.loads(settings.read_text())["skillOverrides"])

    import skill_listing_settings as sls
    real = sls.atomic_write_settings_text

    class Crash(BaseException):
        pass

    def interrupted(*a, **k):
        if crash_after_write:
            real(*a, **k)
        raise Crash()

    with monkeypatch.context() as m:
        m.setattr(sls, "atomic_write_settings_text", interrupted)
        with pytest.raises(Crash):
            slp.revert_policy(measure)
    assert json.loads(slp.policy_path(snap).read_text())["state"] == slp.STATE_REVERTING

    slp.maybe_daily_apply(measure, cwd=lever["work_dir"])
    assert json.loads(slp.policy_path(snap).read_text())["state"] == slp.STATE_REVERTED
    assert settings.read_text(encoding="utf-8") == RAW
    # An explicit apply afterwards is still allowed.
    assert slp.apply_policy(measure, automatic=False, cwd=lever["work_dir"])["state"] == slp.STATE_APPLIED


def test_uninstall_finishes_when_the_user_already_deleted_settings(lever):
    slp.apply_policy(lever["measure"], automatic=False, cwd=lever["work_dir"])
    lever["user_settings"].unlink()
    res = slp.cleanup_preview_and_revert(lever["measure"])
    assert res["errors"] == [] and not slp.policy_dir(lever["snap_dir"]).exists()
    assert not lever["user_settings"].exists()


def test_room_refilled_by_the_host_is_not_credited(lever):
    """The host fills a fixed budget: text we free comes back as longer neighbours.

    KNOWN-BAD CONTROL: fails when the growth of entries we did not change is not subtracted.
    """
    def listing(owned_text, neighbour_text):
        lines = [f"- {n}{owned_text}" for n in OWNED] + [f"- kept-{i}: {neighbour_text}" for i in range(2)]
        return {"type": "attachment", "timestamp": _ts(31),
                "attachment": {"type": "skill_listing", "isInitial": True, "content": "\n".join(lines)}}

    turns = [_turn(30, first=True), _turn(29)]
    lever["record"]("before", turns, [listing(f": {DESC}", DESC[:30])])
    slp.apply_policy(lever["measure"], automatic=False, cwd=lever["work_dir"])

    # Half the freed text went to the two kept skills, whose descriptions had been cut.
    _start(lever, "refilled")
    res = lever["record"]("refilled", turns, [listing("", DESC[:75])])
    cost = slp.estimate_tokens_fast
    freed = sum(cost(f"- {n}: {DESC}") - cost(f"- {n}") for n in OWNED)
    refilled = sum(cost(f"- kept-{i}: {DESC[:75]}") - cost(f"- kept-{i}: {DESC[:30]}") for i in range(2))
    assert refilled > 20 and res["tokens_saved"] == 2 * (freed - refilled)

    # All of it went back: nothing was saved, nothing is credited.
    _start(lever, "all-refilled")
    assert lever["record"]("all-refilled", turns, [listing("", DESC * 2)])["inserted"] == 0


def test_first_automatic_apply_waits_until_a_full_listing_was_recorded(lever):
    """Shortening before any listing was seen leaves no "before": no credit, for good."""
    measure, settings = lever["measure"], lever["user_settings"]
    waiting = slp.maybe_daily_apply(measure, cwd=lever["work_dir"])
    assert (waiting["changed"], waiting.get("reason")) == (False, "waiting_for_first_listing")
    assert settings.read_text(encoding="utf-8") == RAW

    # The next session that ends leaves its listing behind, and the same call goes through.
    turns = [_turn(30, first=True), _turn(29)]
    lever["record"]("first", turns, [_listing(31, full=OWNED)])
    assert slp.maybe_daily_apply(measure, cwd=lever["work_dir"])["owned_keys"] == list(OWNED)

    _start(lever, "second")
    assert lever["record"]("second", turns, [_listing(31, short=OWNED)])["tokens_saved"] > 0


def test_explicit_apply_does_not_wait(lever):
    assert slp.apply_policy(lever["measure"], automatic=False, cwd=lever["work_dir"])["owned_keys"] == list(OWNED)
