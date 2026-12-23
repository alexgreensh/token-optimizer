"""A history too big for one background rebuild is finished in several rounds."""
import json
import os
import sqlite3
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "token-optimizer" / "scripts"
sys.path.insert(0, str(SCRIPTS))

from _measure import selfheal_guard as guard  # noqa: E402

DAY = 24 * 3600
QUARTER = 15 * 60
TIME, MEMORY = "time 1502s > 1500s", "memory 1600MB > 1536MB"


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    for name in ("MAX_SECONDS", "MAX_MB", "BACKOFF_SECONDS"):
        monkeypatch.delenv("TOKEN_OPTIMIZER_SELFHEAL_" + name, raising=False)
    monkeypatch.setattr(guard, "_round", {}, raising=False)


def store(folder, name, changed):
    """One result as report_work.cached writes it, about a file last changed then."""
    with sqlite3.connect(folder / "report-inputs.db") as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS inputs (kind TEXT, source BLOB, stamp TEXT, "
                     "value BLOB, PRIMARY KEY(kind,source)) WITHOUT ROWID")
        conn.execute("INSERT OR REPLACE INTO inputs VALUES ('listing',?,?,x'00')",
                     (name.encode(), json.dumps(([1, 2], (int(changed * 1e9), 10, 5), None, None))))
    conn.close()


def begin(folder, page=None):
    guard.start(folder, **({"page": page} if page else {}), exit_fn=lambda code: None)


def later(folder, seconds):
    """Let the marker and the rounds in it be this much older."""
    marker = folder / guard.BACKOFF_NAME
    lines = marker.read_text().splitlines()
    lines[2] = "started " + " ".join(str(int(at) - seconds) for at in lines[2].split()[1:])
    mtime = marker.stat().st_mtime - seconds
    marker.write_text("\n".join(lines) + "\n")
    os.utime(marker, (mtime, mtime))


def blocked_for(folder):
    """Seconds after the stop at which hooks may start the next round."""
    mtime = (folder / guard.BACKOFF_NAME).stat().st_mtime
    for wait in (QUARTER, DAY):
        if guard.backoff_active(folder, now=mtime + wait - 1) and not guard.backoff_active(folder, now=mtime + wait + 1):
            return wait
    return None


def a_round(folder, reason=TIME, new=None, changed=None):
    begin(folder)
    if new:
        store(folder, new, time.time() - 5 * DAY if changed is None else changed)
    guard._write_backoff(folder, reason)
    return blocked_for(folder)


def test_a_round_with_new_results_is_followed_after_15_minutes(tmp_path):
    store(tmp_path, "old", time.time() - 9 * DAY)
    assert a_round(tmp_path, new="more") == QUARTER
    lines = (tmp_path / guard.BACKOFF_NAME).read_text().splitlines()
    assert lines[0] == TIME and lines[1] == "round 1 of 4" and lines[3] == "wait 900"


def test_a_first_round_without_a_store_file_counts_what_it_stored(tmp_path):
    assert a_round(tmp_path, new="first") == QUARTER


def test_a_file_read_again_after_an_update_is_progress(tmp_path):
    store(tmp_path, "same", time.time() - 9 * DAY)
    assert a_round(tmp_path, new="same", changed=time.time() - 8 * DAY) == QUARTER


def test_a_round_without_new_results_rests_a_day(tmp_path):
    store(tmp_path, "old", time.time() - 9 * DAY)
    assert a_round(tmp_path) == DAY


def test_a_session_in_use_is_not_progress(tmp_path):
    """It changes between two rounds, so it gives a new result every time."""
    assert a_round(tmp_path, new="history") == QUARTER
    later(tmp_path, QUARTER + 1)
    assert a_round(tmp_path, new="in use", changed=time.time() - 60) == DAY


def test_memory_rests_a_day_with_or_without_new_results(tmp_path):
    assert a_round(tmp_path, MEMORY, new="more") == DAY
    assert guard.check(tmp_path, started=0, now=700, rss_mb=1600).startswith("memory")


def test_an_unreadable_store_is_not_progress(tmp_path):
    (tmp_path / "report-inputs.db").write_text("not a database" * 100)
    assert a_round(tmp_path) == DAY


def test_the_fourth_round_rests_a_day_and_then_it_starts_over(tmp_path):
    for number in range(1, 4):
        assert a_round(tmp_path, new="n%d" % number) == QUARTER, number
        later(tmp_path, QUARTER + 600)
    assert a_round(tmp_path, new="n4") == DAY
    assert "round 4 of 4" in (tmp_path / guard.BACKOFF_NAME).read_text()
    later(tmp_path, DAY + 1)
    assert not guard.backoff_active(tmp_path)
    assert a_round(tmp_path, new="n5") == QUARTER
    assert "round 1 of 4" in (tmp_path / guard.BACKOFF_NAME).read_text()


def test_never_more_than_four_rounds_in_any_24_hours(tmp_path):
    """Also when hooks fire rarely, so that a fixed day would have ended in between."""
    clock, starts = 0, []
    for number in range(40):
        starts.append(clock)
        wait = a_round(tmp_path, new="n%d" % number)
        gap = wait + 600 + (20 * 3600 if number == 0 else 0)
        later(tmp_path, gap)
        clock += gap
    assert max(sum(at <= other < at + DAY for other in starts) for at in starts) == 4


@pytest.mark.parametrize("text", [
    "", "time 602s > 600s\n", "time\nround 1 of 4\nstarted 17664\n", "\x00\xff" * 50,
    "time\nround 1 of 4\nstarted x\nwait 900\n", "time\nround 1 of 4\nstarted 1\nwait 900\nmore\n"])
def test_an_old_or_damaged_marker_is_the_full_rest(tmp_path, text):
    (tmp_path / guard.BACKOFF_NAME).write_text(text, encoding="latin-1")
    assert blocked_for(tmp_path) == DAY


def test_a_clock_set_back_does_not_forget_the_rounds(tmp_path):
    a_round(tmp_path, new="one")
    later(tmp_path, -3 * DAY)
    a_round(tmp_path, new="two")
    assert "round 2 of 4" in (tmp_path / guard.BACKOFF_NAME).read_text()


def test_only_a_newly_written_page_ends_the_rounds(tmp_path):
    page = tmp_path / "dashboard.html"
    page.write_text("old")
    a_round(tmp_path, new="one")
    later(tmp_path, QUARTER + 1)
    begin(tmp_path, page)
    guard.finished(tmp_path, page)  # another report was running: the old page came back
    assert (tmp_path / guard.BACKOFF_NAME).exists() and not guard.backoff_active(tmp_path)
    page.write_text("new page")
    guard.finished(tmp_path, page)
    assert not (tmp_path / guard.BACKOFF_NAME).exists()


def run_child(tmp_path, code, **env):
    state = tmp_path / "home" / ".claude" / "_backups" / "token-optimizer"
    base = {k: v for k, v in os.environ.items() if not k.startswith(("TOKEN_OPTIMIZER", "CLAUDE"))}
    base.update(HOME=str(tmp_path / "home"), USERPROFILE=str(tmp_path / "home"),
                CLAUDE_CONFIG_DIR=str(tmp_path / "home" / ".claude"), TOKEN_OPTIMIZER_SNAPSHOT_DIR=str(state),
                TOKEN_OPTIMIZER_RUNTIME="claude", TOKEN_OPTIMIZER_INTERACTIVE="1", **env)
    head = "import sys, time\nsys.path.insert(0, %r)\nimport measure as m\nfrom pathlib import Path\n" % str(SCRIPTS)
    return subprocess.run([sys.executable, "-c", head + textwrap.dedent(code)], env=base, capture_output=True,
                          text=True, encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL, timeout=60)


BUILD = """
    from _measure import report_work
    def slow_build(days=None, quiet=False, force=False):
        read = []
        for path in sorted(Path(%r).glob("*.jsonl")):
            if len(read) == 2:
                time.sleep(40)  # two files are all that fits into one round
            report_work.cached("listing", path, lambda: read.append(path) or 1)
        if %r:
            time.sleep(40)
        m.DASHBOARD_PATH.write_text("the new page")
        return str(m.DASHBOARD_PATH)
    m.generate_standalone_dashboard = report_work.guarded(slow_build)
    m.SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)
    print(m.SNAPSHOT_DIR)
    sys.stdout.flush()
    m._dispatch_dashboard(["--quiet", "--days", "30"])
"""


@pytest.mark.parametrize("stuck", [False, True])
def test_real_rounds_reach_the_page_or_stop_when_stuck(tmp_path, stuck):
    files = tmp_path / "files"
    files.mkdir()
    for number in range(3):
        path = files / ("%02d.jsonl" % number)
        path.write_text("{}\n")
        os.utime(path, (time.time() - DAY, time.time() - DAY))
    waits = []
    for _ in range(4):
        done = run_child(tmp_path, BUILD % (str(files), stuck), TOKEN_OPTIMIZER_DASHBOARD_SELFHEAL="1",
                         TOKEN_OPTIMIZER_SELFHEAL_MAX_SECONDS="1")
        folder = Path(done.stdout.splitlines()[0])
        if done.returncode == 0:
            break
        assert done.returncode == 3, done.stderr
        waits.append(blocked_for(folder))
        if waits[-1] == DAY:
            break
        later(folder, QUARTER + 1)
    if stuck:
        assert waits == [QUARTER, QUARTER, DAY]  # two files, the third, nothing new
    else:
        assert done.returncode == 0 and waits == [QUARTER]
        assert not (folder / guard.BACKOFF_NAME).exists()


def test_a_person_opening_the_dashboard_is_never_held_up(tmp_path):
    code = """
        m.SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)
        (m.SNAPSHOT_DIR / "dashboard.heal.backoff").write_text("time 602s > 600s\\n")
        from _measure import selfheal_guard
        assert selfheal_guard.backoff_active(m.SNAPSHOT_DIR)
        def build(days=None, quiet=False, force=False):
            time.sleep(4)
            m.DASHBOARD_PATH.write_text("the new page")
            return str(m.DASHBOARD_PATH)
        m.generate_standalone_dashboard = build
        m._dispatch_dashboard(["--quiet", "--days", "30"])
    """
    done = run_child(tmp_path, code, TOKEN_OPTIMIZER_SELFHEAL_MAX_SECONDS="1")
    assert done.returncode == 0, done.stderr
