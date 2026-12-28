"""`measure.py dashboard` shows the last page at once, with its time, and renews it behind (5.13.89)."""
import io
import json
import os
import re
import shutil
import signal
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from test_dashboard_user_flag import _run, m  # noqa: F401 - m is a fixture

OLD = time.time() - 7200
FILE = OLD + 600  # written later than its numbers were read
PAGE = ("<html><body><p>%%s</p><script>window.__TOKEN_DATA__ = {\"generated_at\": \"%s\"};</script></body></html>\n"
        % time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(OLD)))


@pytest.fixture
def cli(m, monkeypatch, tmp_path):  # noqa: F811
    """The command with a build and a browser that only take notes."""
    monkeypatch.setattr(m, "RUNTIME_DIR", tmp_path / "runtime")
    monkeypatch.setattr(m, "_dashboard_on_disk_is_newer", lambda _path: False)
    m.DASHBOARD_PATH.parent.mkdir(parents=True, exist_ok=True)
    m.log = []
    monkeypatch.setattr(m, "_open_dashboard", lambda **_kw: m.log.append(("open", m.DASHBOARD_PATH.read_text())))

    def build(**_kw):
        m.log.append(("build",))
        m.DASHBOARD_PATH.write_text(PAGE % "new")
        return str(m.DASHBOARD_PATH)
    monkeypatch.setattr(m, "generate_standalone_dashboard", build)
    return m


def _old_page(mod):
    mod.DASHBOARD_PATH.write_text(PAGE % "old")
    os.utime(mod.DASHBOARD_PATH, (FILE, FILE))


def _state(page):
    found = re.findall(r"var S = (\{.*?\});", page)
    assert len(found) <= 1
    return json.loads(found[0]) if found else None


def test_the_last_page_is_open_before_the_new_one_is_made(cli, capsys):
    _old_page(cli)
    assert _run(cli, ["dashboard", "--user"]) == 0
    assert [row[0] for row in cli.log] == ["open", "build"]
    shown = cli.log[0][1]
    assert "old" in shown and _state(shown)["state"] == "running" and _state(shown)["page"] == int(OLD)
    assert cli.DASHBOARD_PATH.read_text() == PAGE % "new"
    out = capsys.readouterr().out
    assert "as of %s" % time.strftime("%H:%M", time.localtime(OLD)) in out or time.strftime("%Y-%m-%d", time.localtime(OLD)) in out
    assert out.strip().endswith("Renewed.")


@pytest.mark.parametrize("how", ["crash", "stopped", "nothing"])
def test_a_failed_renewal_is_on_the_page_and_in_the_terminal(cli, monkeypatch, capsys, how):
    _old_page(cli)

    def build(**_kw):
        if how != "nothing":
            raise RuntimeError("broken") if how == "crash" else KeyboardInterrupt()
    monkeypatch.setattr(cli, "generate_standalone_dashboard", build)
    if how == "nothing":
        assert _run(cli, ["dashboard", "--user"]) == 1
    else:
        with pytest.raises((RuntimeError, KeyboardInterrupt)):
            cli._dispatch_dashboard(["dashboard", "--user"])
    page = cli.DASHBOARD_PATH.read_text()
    assert "old" in page and _state(page)["state"] == "failed"
    assert "could not be renewed" in capsys.readouterr().out


@pytest.mark.parametrize("damage", [PAGE[:-20], PAGE[60:], PAGE.replace("{", "[", 1), PAGE.replace("{", "null; {", 1), "", b"\xff\xfe"],
                         # PAGE holds the time; a test name with it differs between two collections.
                         ids=["end-cut-off", "start-cut-off", "wrong-bracket", "no-data", "empty", "not-text"])
def test_a_damaged_page_is_not_shown(cli, capsys, damage):
    cli.DASHBOARD_PATH.write_bytes(damage if isinstance(damage, bytes) else damage.encode())
    assert _run(cli, ["dashboard", "--user"]) == 0
    assert cli.log == [("build",), ("open", PAGE % "new")]
    out = capsys.readouterr().out
    assert "damaged" in out and "first page" not in out and "as of" not in out


def test_the_template_makes_a_page_that_can_be_shown(cli):
    template = Path(__file__).resolve().parents[1] / "skills" / "token-optimizer" / "assets" / "dashboard.html"
    from _measure import page_at_once
    page = template.read_text(encoding="utf-8")
    cli.DASHBOARD_PATH.write_text(page, encoding="utf-8")
    with pytest.raises(ValueError):
        page_at_once.Shown([str(cli.DASHBOARD_PATH)])
    data = json.dumps({"generated_at": "2026-12-01T10:00:00.500000"})
    cli.DASHBOARD_PATH.write_text(page.replace("window.__TOKEN_DATA__ = null;", "window.__TOKEN_DATA__ = %s;" % data, 1), encoding="utf-8")
    shown = page_at_once.Shown([str(cli.DASHBOARD_PATH)])
    assert shown.time == time.mktime((2026, 12, 1, 10, 0, 0, 0, 0, -1)) + 0.5
    shown.note("failed")
    assert _state(cli.DASHBOARD_PATH.read_text(encoding="utf-8"))["state"] == "failed"


def _refuse(monkeypatch, times, then=lambda: None):
    """os.replace as Windows does it while somebody has the page open."""
    from _measure import page_at_once
    real, refused = os.replace, []

    def replace(src, dst, **kw):
        if len(refused) < times:
            refused.append(dst)
            then()
            raise PermissionError(13, "in use", str(dst))
        return real(src, dst, **kw)
    monkeypatch.setattr(page_at_once, "_WINDOWS", True, raising=False)
    monkeypatch.setattr(page_at_once.os, "replace", replace)
    monkeypatch.setattr(page_at_once, "time", SimpleNamespace(time=time.time, sleep=lambda _s: None))
    return refused


@pytest.mark.parametrize("times,hook,tries,state", [(3, "", 3, "failed"), (99, "", 21, None), (3, "1", 1, None)],
                         ids=["short", "for-good", "a-hook-never-waits"])
def test_a_note_waits_until_the_page_is_not_open(cli, monkeypatch, times, hook, tries, state):
    from _measure import page_at_once
    monkeypatch.setenv("TOKEN_OPTIMIZER_HOOK_STARTED_WALL", hook)
    _old_page(cli)
    refused = _refuse(monkeypatch, times)
    page_at_once.Shown([str(cli.DASHBOARD_PATH)]).note("failed")
    assert (_state(cli.DASHBOARD_PATH.read_text()) or {}).get("state") == state
    assert len(refused) == tries and not list(cli.DASHBOARD_PATH.parent.glob("*.tmp"))


def test_a_note_that_waited_does_not_replace_a_newer_page(cli, monkeypatch):
    from _measure import page_at_once
    _old_page(cli)
    _refuse(monkeypatch, 1, then=lambda: cli.DASHBOARD_PATH.write_text(PAGE % "new"))
    page_at_once.Shown([str(cli.DASHBOARD_PATH)]).note("failed")
    assert cli.DASHBOARD_PATH.read_text() == PAGE % "new"


def test_after_a_lost_note_the_next_one_still_has_another_length(cli):
    from _measure import page_at_once
    _old_page(cli)
    shown = page_at_once.Shown([str(cli.DASHBOARD_PATH)])
    lengths = []
    for shown.beats in (0, 2, 4, 5):  # 1 and 3 could not be written
        shown.note("running", page_at_once.SILENT_S)
        lengths.append(len(cli.DASHBOARD_PATH.read_text()))
    assert all(one != two for one, two in zip(lengths, lengths[1:]))


def test_a_running_build_keeps_signing_and_a_killed_one_stops(cli, monkeypatch):
    from _measure import page_at_once
    _old_page(cli)
    monkeypatch.setattr(page_at_once, "BEAT_S", 0.02)
    seen = []

    def build(**_kw):
        until = time.monotonic() + 10
        while len(seen) < 3 and time.monotonic() < until:
            time.sleep(0.002)  # Windows replaces no file that is open
            try:
                page = cli.DASHBOARD_PATH.read_text()
            except PermissionError:
                continue  # and opens none that is being replaced
            if not seen or page != seen[-1]:
                seen.append(page)
        raise RuntimeError("broken")
    monkeypatch.setattr(cli, "generate_standalone_dashboard", build)
    with pytest.raises(RuntimeError):
        cli._dispatch_dashboard(["dashboard", "--user"])
    assert len(seen) == 3 and {_state(page)["state"] for page in seen} == {"running"}
    assert all(len(one) != len(two) for one, two in zip(seen, seen[1:])), "the page only asks for the length"
    assert {_state(page)["limit"] for page in seen} == {page_at_once.SILENT_S} and page_at_once.SILENT_S <= 180
    last = cli.DASHBOARD_PATH.read_text()
    assert _state(last)["state"] == "failed"
    time.sleep(0.1)
    assert cli.DASHBOARD_PATH.read_text() == last, "nothing is signed after the end"


@pytest.mark.skipif(os.name == "nt", reason="POSIX signals")
@pytest.mark.parametrize("name", ["SIGHUP", "SIGTERM"])
def test_a_closed_terminal_is_a_failed_renewal(cli, monkeypatch, name):
    _old_page(cli)
    before = signal.getsignal(getattr(signal, name))

    def build(**_kw):
        assert signal.getsignal(getattr(signal, name)) != signal.SIG_DFL, "it would end without a word"
        os.kill(os.getpid(), getattr(signal, name))
    monkeypatch.setattr(cli, "generate_standalone_dashboard", build)
    signal.signal(getattr(signal, name), signal.SIG_DFL)
    try:
        assert _run(cli, ["dashboard", "--user"]) == 128 + getattr(signal, name)
        assert signal.getsignal(getattr(signal, name)) == signal.SIG_DFL
    finally:
        signal.signal(getattr(signal, name), before)
    assert _state(cli.DASHBOARD_PATH.read_text())["state"] == "failed"


def test_a_person_who_waits_gets_the_fast_build(cli, monkeypatch):
    from _measure import report_work
    for argv, fast in ((["measure.py", "dashboard", "--user"], True), (["measure.py", "dashboard", "--user", "--quiet"], False),
                       (["measure.py", "dashboard"], False)):
        monkeypatch.setattr(report_work.sys, "argv", argv)
        monkeypatch.setattr(report_work.sys, "stderr", io.StringIO())
        assert report_work._someone_waits() is fast, argv


def test_every_build_gives_way_to_everything_else(cli, monkeypatch):
    from _measure import report_work
    pace = []
    monkeypatch.setattr(report_work, "_give_way", lambda: pace.append("gives way"))
    monkeypatch.setattr(report_work, "explicit_hook", lambda: False)
    for argv in (["measure.py", "dashboard", "--user"], ["measure.py", "dashboard"]):
        monkeypatch.setattr(report_work.sys, "argv", argv)
        monkeypatch.setattr(report_work.sys, "stderr", io.StringIO())
        assert report_work.guarded(lambda: "built")() == "built"
        assert pace == ["gives way"]
        pace.clear()


def test_a_build_that_moves_to_the_background_says_so(cli, monkeypatch, capsys):
    _old_page(cli)

    def build(**_kw):
        raise cli._HookTimeout()
    monkeypatch.setattr(cli, "generate_standalone_dashboard", build)
    monkeypatch.setattr(cli, "_spawn_detached_dashboard_selfheal", lambda **_kw: True)
    assert _run(cli, ["dashboard", "--user"]) == 1
    assert _state(cli.DASHBOARD_PATH.read_text())["state"] == "behind"
    assert "in the background" in capsys.readouterr().out
    monkeypatch.setattr(cli, "_spawn_detached_dashboard_selfheal", lambda **_kw: None)
    assert _run(cli, ["dashboard", "--user"]) == 1
    assert _state(cli.DASHBOARD_PATH.read_text())["state"] == "failed", "nobody is making a page"
    from _measure import report_work
    with report_work.single_flight(cli.SNAPSHOT_DIR) as held:
        assert held
        assert _run(cli, ["dashboard", "--user"]) == 1
    assert _state(cli.DASHBOARD_PATH.read_text())["state"] == "busy"


def test_a_second_command_leaves_the_first_one_its_page(cli, capsys):
    """The second one meets the build of the first and gets the old page back."""
    from _measure import page_at_once, report_work
    _old_page(cli)
    first = page_at_once.show(cli)
    with report_work.single_flight(cli.SNAPSHOT_DIR) as held:
        assert held
        cli.generate_standalone_dashboard = lambda **_kw: str(cli.DASHBOARD_PATH)
        assert _run(cli, ["dashboard", "--user"]) == 0
    page = cli.DASHBOARD_PATH.read_text()
    assert _state(page)["state"] == "busy" and _state(page)["page"] == int(OLD) and page.count('id="to-renewal"') == 1
    assert "Renewed." not in capsys.readouterr().out
    cli.DASHBOARD_PATH.write_text(PAGE % "new")
    page_at_once.finish(cli, first, str(cli.DASHBOARD_PATH))
    assert cli.DASHBOARD_PATH.read_text() == PAGE % "new" and "Renewed." in capsys.readouterr().out


@pytest.mark.parametrize("flags, opened", [(["--quiet"], 0), (["--days", "90"], 1)])
def test_what_must_wait_for_the_new_page(cli, flags, opened):
    _old_page(cli)
    assert _run(cli, ["dashboard", "--user", *flags]) == 0
    assert [row for row in cli.log if row[0] == "open"] == [("open", PAGE % "new")] * opened
    assert cli.log[0] == ("build",)


def _quiet_hook(mod, monkeypatch, popen):
    """The old SessionEnd hooks run this in a home without a page. Only the child process is a stand-in."""
    monkeypatch.setattr(mod.sys, "argv", ["measure.py", "dashboard", "--quiet"])
    monkeypatch.setattr(mod, "_running_under_hook", lambda: True)
    monkeypatch.setattr(mod.subprocess, "Popen", popen)
    assert not mod.DASHBOARD_PATH.exists()
    return _run(mod, ["dashboard", "--quiet"])


@pytest.mark.parametrize("build", ["started here", "started by another", "running"])
def test_a_quiet_run_is_no_failure_while_the_page_is_being_made(m, monkeypatch, build):  # noqa: F811
    started = []

    def popen(argv, **_kw):
        started.append(argv)
        return SimpleNamespace(pid=os.getppid())
    m.SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)
    if build == "running":
        with m._dashboard_selfheal_build_lock() as held:
            assert held
            assert _quiet_hook(m, monkeypatch, popen) == 0
    else:
        if build == "started by another":
            (m.SNAPSHOT_DIR / m._DASHBOARD_HEAL_LOCK_NAME).write_text(str(os.getppid()))
        assert _quiet_hook(m, monkeypatch, popen) == 0
    assert len(started) == (build == "started here")


@pytest.mark.parametrize("why", ["cannot start", "old marker", "the build itself fails"])
def test_a_quiet_run_without_a_page_or_a_build_is_a_failure(m, monkeypatch, why):  # noqa: F811
    def popen(argv, **_kw):
        raise OSError("process table full")
    m.SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)
    marker = m.SNAPSHOT_DIR / m._DASHBOARD_HEAL_LOCK_NAME
    if why == "old marker":  # its number may belong to any program by now
        marker.write_text(str(os.getppid()))
        os.utime(marker, (OLD, OLD))
    if why == "the build itself fails":
        marker.write_text(str(os.getpid()))
        monkeypatch.setenv("TOKEN_OPTIMIZER_DASHBOARD_SELFHEAL", "1")
        monkeypatch.setattr(m, "generate_standalone_dashboard", lambda **_kw: None)
    assert _quiet_hook(m, monkeypatch, popen) == 1


def test_the_first_page_has_a_waiting_line(cli, capsys):
    assert _run(cli, ["dashboard", "--user"]) == 0
    assert [row[0] for row in cli.log] == ["build", "open"]
    assert "Making your first page" in capsys.readouterr().out


def test_the_note_keeps_the_time_of_the_page(cli):
    from _measure import page_at_once
    _old_page(cli)
    before = os.stat(cli.DASHBOARD_PATH).st_mtime_ns
    shown = page_at_once.show(cli)
    shown.note("failed")
    page = cli.DASHBOARD_PATH.read_text()
    assert page.count('id="to-renewal"') == 1 and _state(page)["state"] == "failed"
    assert os.stat(cli.DASHBOARD_PATH).st_mtime_ns == before
    assert os.listdir(cli.DASHBOARD_PATH.parent).count("dashboard.html") == 1
    assert not [name for name in os.listdir(cli.DASHBOARD_PATH.parent) if name.endswith(".tmp")]


def test_a_new_page_is_never_replaced_by_the_old_one(cli, monkeypatch):
    from _measure import page_at_once
    _old_page(cli)
    shown, real = page_at_once.show(cli), os.utime

    def newer(*args, **kwargs):  # another command finishes while the note is being written
        real(*args, **kwargs)
        cli.DASHBOARD_PATH.write_text(PAGE % "new")
    monkeypatch.setattr(page_at_once.os, "utime", newer)
    shown.note("failed")
    assert cli.DASHBOARD_PATH.read_text() == PAGE % "new"


def test_a_page_of_a_newer_version_gets_no_note(cli, monkeypatch):
    _old_page(cli)
    monkeypatch.setattr(cli, "_dashboard_on_disk_is_newer", lambda _path: True)
    monkeypatch.setattr(cli, "generate_standalone_dashboard", lambda **_kw: str(cli.DASHBOARD_PATH))
    assert _run(cli, ["dashboard", "--user"]) == 0
    assert [row[0] for row in cli.log] == ["open"] and cli.DASHBOARD_PATH.read_text() == PAGE % "old"


HARNESS = """
var said = [], reloads = 0, ticks = [], asked = [], answers = ANSWERS, a;
var box = {style: {}, setAttribute: function () {}, set textContent(v) { said.push(v); }};
var document = {getElementById: function () { return box; }, querySelector: function () { return null; },
  body: {insertBefore: function () {}, firstChild: null}};
var window = {scrollY: 0, scrollTo: function () {}};
var sessionStorage = {getItem: function () { return null; }, setItem: function () {}, removeItem: function () {}};
var location = {protocol: PROTOCOL, pathname: '/p', reload: function () { reloads++; }};
var setInterval = function (f) { ticks.push(f); return 1; };
var fetch = function (path, how) { asked.push(how.method);
  if (how.method === 'HEAD') a = answers.length > 1 ? answers.shift() : answers[0];  // GET fetches what HEAD has seen
  var now = a; return Promise.resolve({ok: true, text: function () { return Promise.resolve(now[2]); }, headers: {get: function (n) {
    return n === 'Content-Length' ? now[1] : new Date(now[0] * 1000).toUTCString(); }}}); };
SCRIPT
(async function () {
  for (var i = 0; i < 3; i++) { await new Promise(function (r) { setTimeout(r, 1); }); ticks[0](); }
  await new Promise(function (r) { setTimeout(r, 1); });
  console.log(JSON.stringify({said: said, reloads: reloads, gets: asked.join(' ').split('GET').length - 1}));
})();
"""


def test_what_the_page_says_and_when_it_switches(cli):
    node = shutil.which("node")
    if not node:
        pytest.skip("node runs the page's own script")
    from _measure import page_at_once

    def note(**state):
        return page_at_once._HTML % json.dumps({"state": "running", "page": int(OLD), "file": int(FILE), "at": int(time.time()),
                                                "limit": page_at_once.SILENT_S, "pad": "", **state})

    def page(answers=None, protocol="http:", **state):
        script = re.search(r"<script>(.*)</script>", note(**state), re.S).group(1)
        answers = answers or [[int(FILE), "10", note(**state)]]
        code = HARNESS.replace("PROTOCOL", json.dumps(protocol)).replace("ANSWERS", json.dumps(answers)).replace("SCRIPT", script)
        out = subprocess.run([node, "-e", code], capture_output=True, encoding="utf-8", check=True, timeout=30).stdout
        return json.loads(out.replace("\u202f", " "))

    def clock(when):
        return time.strftime("%I:%M %p", time.localtime(when)).lstrip("0")
    live = page()
    assert live["said"][0].startswith("As of ") and "Renewing." in live["said"][0]
    assert clock(OLD) in live["said"][0] and clock(FILE) not in live["said"][0], "the time of its numbers"
    assert live["reloads"] == 0 and live["gets"] == 1, "the page itself is not fetched every two seconds"
    old, new = [int(FILE), "10", note()], [int(time.time()), "10", "<html>"]
    assert page([old, new, old])["reloads"] == 1, "once, when the file changed"
    assert page(protocol="file:")["reloads"] == 3, "a file cannot ask, it looks again"
    failed = page([old, [int(FILE), "17", note(state="failed")]])
    assert "Renewing." in failed["said"][0] and "Renewing failed at " in failed["said"][-1] and clock(OLD) in failed["said"][-1]
    assert failed["reloads"] == 0
    silent = int(time.time()) - page_at_once.SILENT_S - 1
    dead = page(at=silent)
    assert "did not finish" in dead["said"][-1] and dead["reloads"] == 0
    assert "Renewing." in page([[int(FILE), "11", note()]], at=silent)["said"][-1], "a new sign of life"
    assert "Another report is running" in page(state="busy")["said"][0]
    assert "in the background" in page(state="behind")["said"][0]
