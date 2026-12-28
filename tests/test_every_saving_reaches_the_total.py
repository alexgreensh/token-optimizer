"""Every saving that is new in 5.13.89 stands in the two amounts a person reads.

End to end: made-up sessions as the new version leaves them on disk, the normal collect, the
normal dashboard build. The home is empty otherwise, so the 30-day amount and the
since-install amount must be exactly the saving. The twin of each test is the same session
with the saving switched off, and must show 0 and leave no row.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time

import pytest

import test_keepwarm_in_session as keepwarm
import test_listing_trim as guides
import test_shared_prefix_savings as listings
import test_tool_loading as tools
from test_keepwarm_arm_dedup import m  # noqa: F401  (fixture under `terminal`)
from test_keepwarm_in_session import terminal  # noqa: F401  (fixture)
from test_lever_materialize import measure  # noqa: F401  (fixture: a facade in a temp HOME)
from test_tool_loading import CORE, facade, listed, receipt, reply, shape, write  # noqa: F401

from _measure import lever_materialize, suggestion_savings, tool_loading  # noqa: E402
import shell_noise  # noqa: E402

MODEL = "claude-opus-5-6"
START = tools.NOW - timedelta(hours=3)
SCRIPTS = tools.REPO / "skills" / "token-optimizer" / "scripts"
KINDS = ("tool_schema_deferral", "listing_trim", "shared_prefix_estimated", "suggestion_skipped_estimated")


def requests(count, **usage):
    """Each request reads what the one before left in the cache and writes 300 tokens more."""
    return [reply(f"m{i}", START + timedelta(minutes=i), model=MODEL, **{"cr": 60_000 + 300 * i, "w1": 300, **usage})
            for i in range(count)]


def booked(facade):
    """What the ledger holds for the savings under test, whatever the page makes of it."""
    conn = sqlite3.connect(facade.TRENDS_DB)
    try:
        return conn.execute("SELECT COALESCE(SUM(cost_saved_usd), 0), COUNT(*) FROM savings_events WHERE event_type IN (?,?,?,?)",
                            KINDS).fetchone()
    finally:
        conn.close()


def amounts(facade, collect=True):
    """(30 days, since install), as the dashboard is built after a collect."""
    if collect:
        facade.collect_sessions(days=30, quiet=True)
    data = facade._dashboard_savings_data(days=30)
    assert data["savings_headline"]["usd_30d"] == pytest.approx(data["action_savings"]["net_total_usd"])
    return data["action_savings"]["net_total_usd"], ((data.get("since_install") or {}).get("all_in") or {}).get("total_usd") or 0.0


def stands_in_both(facade, on):
    month, since = amounts(facade)
    usd, rows = booked(facade)
    if on:
        assert rows == 1 and usd > 0.01, "the made-up session has to be worth more than a cent"
    else:
        assert (usd, rows) == (0, 0)
    assert month == pytest.approx(usd, abs=1e-3)
    assert since == pytest.approx(usd, abs=0.0051)


# The four savings counted from a session's own file. Each writes the session the way the new version
# leaves it behind, or with the saving switched off, and returns its path.

def tools_on_demand(facade, home, on=True, count=150):  # noqa: F811
    receipt(facade, "s1", ["Workflow"] if on else [])
    return write(home, "s1", [shape(CORE if on else (*CORE, "Workflow"), ["Workflow"] if on else ()), *requests(count)])


def mcp_names_once(facade, home, on=True, count=150):  # noqa: F811
    names = [f"mcp__a_rather_long_server_name__{i}" for i in range(60)]
    receipt(facade, "s1", [], tool_loading.list_cut(names) if on else 0)
    return write(home, "s1", [shape(CORE), listed(names), *requests(count)])


def shorter_guides(facade, home, on=True, count=150):  # noqa: F811
    if on:
        guides.receipt(facade, "s1")
    return write(home, "s1", [guides.announce(guides.SHORT if on else guides.FULL), *requests(count)])


def shared_listings(facade, home, on=True, count=4):  # noqa: F811
    rows = ([listings.attachment("agent_listing_delta"), listings.attachment("skill_listing")] if on else
            [listings.attachment("agent_listing_delta", listings.wrap(listings.AGENTS)),
             listings.attachment("skill_listing", listings.wrap(listings.SKILLS))])
    prompt = [listings.CORE, listings.SECTION] if on else [listings.CORE]
    first = reply("m0", START, model=MODEL, cr=20_000, w1=listings.WRITE_HIT if on else listings.WRITE_MISS)
    return write(home, "s1", [{"type": "user", "message": {"content": listings.PROMPT}}, *rows, listings.snapshot(*prompt),
                              first, *requests(count)[1:]])


PER_SESSION = [tools_on_demand, mcp_names_once, shorter_guides, shared_listings]


@pytest.mark.parametrize("on", [True, False])
@pytest.mark.parametrize("session", PER_SESSION)
def test_a_saving_counted_from_the_session_file(facade, tmp_path, session, on):  # noqa: F811
    if session is tools_on_demand:  # its size comes from an earlier session that still sent the tool
        write(tmp_path, "earlier", [shape((*CORE, "Workflow")), reply("e0", START - timedelta(days=1), model=MODEL, cr=60_000)])
        facade.collect_sessions(days=30, quiet=True)
    session(facade, tmp_path, on)
    stands_in_both(facade, on)


@pytest.mark.parametrize("session", PER_SESSION)
def test_an_open_session_counts_and_grows_without_counting_twice(facade, tmp_path, session):  # noqa: F811
    """No session ever ends here: nothing but a collect and a dashboard build, twice over the same file."""
    path = session(facade, tmp_path)
    with Path(path).open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(requests(200)[-1]) + "\n")
    stands_in_both(facade, True)
    early = booked(facade)[0]
    with Path(path).open("a", encoding="utf-8") as stream:
        for i in range(100):
            stream.write(json.dumps(reply(f"later{i}", START + timedelta(minutes=175), model=MODEL, cr=120_000 + 300 * i, w1=300)) + "\n")
    stands_in_both(facade, True)  # still one row, and both amounts are that row
    late = booked(facade)[0]
    if session is shared_listings:
        assert late == early, "it saves on the first request only"
    else:
        assert late > early * 1.3
    stands_in_both(facade, True)
    assert booked(facade)[0] == late


class Clock:
    """The time module with a clock that can be moved on."""

    def __init__(self):
        self.ahead = 0.0

    def __getattr__(self, name):
        return getattr(time, name)

    def time(self):
        return time.time() + self.ahead


@pytest.fixture
def turn_ends(facade, monkeypatch):  # noqa: F811
    """What runs on a computer whose sessions stay open: the collect after a turn, never a session end."""
    clock = Clock()
    monkeypatch.setattr(facade, "time", clock)
    monkeypatch.setattr(sys, "argv", ["measure.py", "session-end-flush-worker", "--trigger", "stop", "--quiet", "--defer"])
    return clock


def notes(facade):
    return sorted(lever_materialize.queue_dir(facade.SNAPSHOT_DIR).glob("*.waiting"))


@pytest.mark.parametrize("session", PER_SESSION)
def test_a_session_left_open_counts_after_a_pause(facade, turn_ends, tmp_path, session):  # noqa: F811
    session(facade, tmp_path)
    assert amounts(facade) == (0, 0) and booked(facade) == (0, 0)  # read seconds after the turn, counted later
    turn_ends.ahead = 301
    stands_in_both(facade, True)  # the file has not changed since, another session's turn brought this collect
    assert notes(facade) == []


def test_a_session_that_never_pauses_counts_within_half_an_hour(facade, turn_ends, tmp_path):  # noqa: F811
    path = mcp_names_once(facade, tmp_path)
    counts = []
    for minutes in (0, 10, 20, 29, 31, 40):
        turn_ends.ahead = minutes * 60
        with Path(path).open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(reply(f"t{minutes}", START + timedelta(minutes=175), model=MODEL, cr=60_000, w1=300)) + "\n")
        os.utime(path, (time.time() + turn_ends.ahead,) * 2)
        facade.collect_sessions(days=30, quiet=True)
        counts.append(booked(facade)[1])
    assert counts == [0, 0, 0, 0, 1, 1]
    assert len(notes(facade)) == 1  # the turns after it wait their own half hour


def test_a_session_that_writes_for_hours_is_counted_about_twice_an_hour(facade, turn_ends, tmp_path):  # noqa: F811
    """Six hours, a turn every eight minutes, never a pause of five."""
    path = mcp_names_once(facade, tmp_path)
    for turn in range(46):
        turn_ends.ahead = turn * 480
        with Path(path).open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(reply(f"t{turn}", START + timedelta(minutes=175), model=MODEL, cr=105_000 + 300 * turn, w1=300)) + "\n")
        os.utime(path, (time.time() + turn_ends.ahead,) * 2)
        facade.collect_sessions(days=30, quiet=True)
    conn = sqlite3.connect(facade.TRENDS_DB)
    counts, = conn.execute("SELECT COUNT(*) FROM lever_materialize_receipts WHERE session_uuid = 's1'").fetchone()
    conn.close()
    assert 8 <= counts <= 12
    stands_in_both(facade, True)  # one row, and both amounts are that row


@pytest.mark.parametrize("dies", ["before the note is removed", "before the job is booked"])
def test_a_crash_after_queueing_counts_once(facade, turn_ends, tmp_path, monkeypatch, dies):  # noqa: F811
    mcp_names_once(facade, tmp_path)
    facade.collect_sessions(days=30, quiet=True)
    turn_ends.ahead = 301
    real = Path.unlink

    def unlink(self, *args, **kwargs):
        if self.suffix == ".waiting":
            raise OSError("the process died here")
        return real(self, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", unlink)
        if dies == "before the job is booked":
            with pytest.raises(OSError):
                lever_materialize.queue_waiting(facade)
        else:
            facade.collect_sessions(days=30, quiet=True)
    assert len(notes(facade)) == 1
    stands_in_both(facade, True)
    stands_in_both(facade, True)
    assert notes(facade) == []


def test_a_note_ends_with_its_session_and_never_counts_it_twice(facade, turn_ends, tmp_path):  # noqa: F811
    path = mcp_names_once(facade, tmp_path)
    facade.collect_sessions(days=30, quiet=True)
    assert len(notes(facade)) == 1
    lever_materialize.enqueue_from_flush_args(facade, ["--trigger", "end", "--session-id", "s1", "--transcript-path", str(path)])
    facade.collect_sessions(days=30, quiet=True)
    usd, rows = booked(facade)
    assert rows == 1
    turn_ends.ahead = 301
    facade.collect_sessions(days=30, quiet=True)
    assert booked(facade) == (usd, 1) and notes(facade) == []


@pytest.mark.parametrize("damage", ["transcript", "note"])
def test_a_note_nobody_can_use_is_dropped(facade, turn_ends, tmp_path, damage):  # noqa: F811
    path = mcp_names_once(facade, tmp_path)
    facade.collect_sessions(days=30, quiet=True)
    note, = notes(facade)
    Path(path).unlink() if damage == "transcript" else note.write_text("{", encoding="utf-8")
    assert lever_materialize.queue_waiting(facade) == 0 and notes(facade) == []


def test_the_page_itself_carries_the_amount(facade, tmp_path):  # noqa: F811
    mcp_names_once(facade, tmp_path)
    facade.collect_sessions(days=30, quiet=True)
    page = Path(facade.generate_standalone_dashboard(days=30, quiet=True, force=True)).read_text(encoding="utf-8")
    data = json.JSONDecoder().raw_decode(page, page.index("window.__TOKEN_DATA__ = {") + len("window.__TOKEN_DATA__ = "))[0]
    assert data["savings"]["savings_headline"]["usd_30d"] == pytest.approx(booked(facade)[0], abs=1e-3)


@pytest.mark.parametrize("on", [True, False])
def test_prompt_guesses_paused(facade, tmp_path, on):  # noqa: F811
    sid = "session-guesses"  # under six characters an id counts as unknown, and no real one is that short
    write(tmp_path, sid, requests(4))
    facade.collect_sessions(days=30, quiet=True)
    if on:  # what the module hands over when the next session starts
        at = int((START + timedelta(minutes=10)).timestamp() * 1000)
        assert suggestion_savings.record(facade, {"action": "suggestions-skipped", "skips": [{"sid": sid, "at": at}]})["inserted"] == 1
    stands_in_both(facade, on)


@pytest.mark.parametrize("on", [True, False])
def test_shell_noise(facade, tmp_path, on):  # noqa: F811
    """The real hook, four Bash results with the same startup error, then ten more requests."""
    sid = "3f0c1a52-7d1e-4b7a-9c55-0a1b2c3d4e5f"  # a cut is matched to its session by the UUID every real session has
    path = write(tmp_path, sid, requests(2))
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE", "TOKEN_OPTIMIZER"))}
    env.update(HOME=str(tmp_path), USERPROFILE=str(tmp_path), TOKEN_OPTIMIZER_SNAPSHOT_DIR=str(tmp_path / "data"),
               TOKEN_OPTIMIZER_RUNTIME="claude", TOKEN_OPTIMIZER_SHELL_NOISE="1" if on else "0")
    home = re.sub(r"^([A-Za-z]):", lambda drive: "/" + drive.group(1).lower(), tmp_path.as_posix())  # as Git Bash writes it
    line = f"{home}/.bash_profile: line {{}}: /opt/tool/env: No such file or directory\n"
    # As many lines as fit: the hook leaves a block over its limit alone, and the test folder's name is long.
    noise = "".join(line.format(n) for n in range(50, 50 + shell_noise._MAX_BLOCK_CHARS // len(line)))
    shown = []
    for i in range(4):
        payload = {"session_id": sid, "tool_name": "Bash", "tool_use_id": f"t{i}", "transcript_path": str(path), "cwd": str(tmp_path),
                   "tool_input": {"command": f"./step{i}"},
                   "tool_response": {"stdout": noise + "alpha\nbeta\n", "stderr": "", "interrupted": False, "isImage": False}}
        done = subprocess.run([sys.executable, str(SCRIPTS / "bash_compress_hook.py")], env=env, input=json.dumps(payload),
                              text=True, capture_output=True, timeout=60)
        shown.append("updatedToolOutput" in done.stdout)
    assert shown == ([False, True, True, True] if on else [False] * 4)
    later = datetime.now(timezone.utc) + timedelta(seconds=2)  # after the cuts, however slow the run is
    with Path(path).open("a", encoding="utf-8") as stream:
        for i in range(10):
            stream.write(json.dumps(reply(f"n{i}", later + timedelta(seconds=i), model=MODEL, cr=60_000, w1=300)) + "\n")
    # The first build also books a ledger row for each cut, so only the second would show a sum that takes it in.
    first, second = amounts(facade), amounts(facade)
    conn = sqlite3.connect(facade.TRENDS_DB)
    cut, rows = conn.execute("SELECT COALESCE(SUM(original_tokens - compressed_tokens), 0), COUNT(*) FROM compression_events "
                             "WHERE feature = 'carry_shell_noise_shrink'").fetchone()
    copies, = conn.execute("SELECT COUNT(*) FROM savings_events WHERE event_type = 'carry_result_shrink'").fetchone()
    conn.close()
    assert rows == copies == (3 if on else 0) and (cut > 0) is on
    # By hand, Opus 5.6: all cuts written once by the first of the ten requests (one-hour cache, 8 dollars per
    # million) and read again by the other nine (0.20). Not less, and not a second time.
    by_hand = cut * 8 / 1e6 + cut * 9 * 0.20 / 1e6
    for month, since in (first, second):
        assert month == pytest.approx(by_hand, abs=1e-4) and (month > 0) is on
        assert since == pytest.approx(by_hand, abs=0.0051)


@pytest.mark.parametrize("on", [True, False])
def test_keep_warm_net_of_its_cost(terminal, on):  # noqa: F811
    if on:
        # The session wrote its own context. One that finds it cached at the start owes nothing to the ping.
        terminal.request("one", read=0, write=keepwarm.TOKENS)
        terminal.now += 60
        terminal.ping("one")
        terminal.back("one", 20, cold=False)
    else:
        terminal.facade._write_config_flag("keepwarm_auto", False)
        terminal.request("one")
        terminal.now += 3300
        assert not terminal.book("one", "warm-prepare")["ok"]
    pool = terminal.net()
    month, since = amounts(terminal.facade, collect=False)
    if on:
        assert pool["pings"] == pool["realized_count"] == 1 and pool["spend_usd"] > 0
        assert month == pytest.approx(pool["net_usd"], abs=1e-3) and month > 0.01
        assert since == pytest.approx(month, abs=0.0051)
    else:
        assert pool is None and month == since == 0
