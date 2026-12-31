"""The rebuild that waits behind a running report: no request is lost, whatever happens meanwhile."""
import contextlib
import json
import os
import subprocess
import sys
import time

import pytest

from test_dashboard_publish import SCRIPTS, asked, facade, full_page, host, install, page, pages, use_plugin_data  # noqa: F401
from _measure import dashboard_publish, page_at_once, report_work, selfheal_guard  # noqa: E402

WORKER = """
import json, sys
sys.path.insert(0, sys.argv[1])
import measure
from pathlib import Path
base = Path(sys.argv[2])
assert base in measure.SNAPSHOT_DIR.parents and base in measure.TRENDS_DB.parents
def no_child(*args, **kwargs):
    raise OSError("no children in a test")
done = []
measure.subprocess.Popen = no_child
measure.collect_sessions = lambda **kwargs: done.append("collected")
measure._flush_capture_checkpoint = lambda args: done.append("notes saved")
measure._session_refresh_due = lambda: True
measure._run_session_end_flush_worker(["--trigger", "end"])
print("DONE" + json.dumps([done, measure.DASHBOARD_PATH.exists()]))
"""


@pytest.mark.parametrize("installed,built", [("99.0.0", False), ("1.0.0", True)])
def test_the_real_session_end_worker_keeps_its_notes_after_an_update(tmp_path, installed, built):
    home = tmp_path / "home"
    claude, data = home / ".claude", home / ".claude/plugins/data/token-optimizer-mk/data"
    script = tmp_path / "installed/skills/token-optimizer/scripts/measure.py"
    for folder in (data, script.parent):
        folder.mkdir(parents=True)
    script.touch()
    (claude / "plugins/installed_plugins.json").write_text(json.dumps({"plugins": {"token-optimizer@mk": [
        {"installPath": str(tmp_path / "installed"), "version": installed}]}}))
    env = {key: value for key, value in os.environ.items() if not key.startswith(("CLAUDE", "TOKEN_OPTIMIZER", "CODEX"))}
    env.update(HOME=str(home), USERPROFILE=str(home), CLAUDE_CONFIG_DIR=str(claude), CLAUDE_PLUGIN_DATA=str(data.parent),
               TOKEN_OPTIMIZER_INTERACTIVE="1", TOKEN_OPTIMIZER_RUNTIME="claude", PYTHONDONTWRITEBYTECODE="1")
    run = subprocess.run([sys.executable, "-c", WORKER, str(SCRIPTS), str(tmp_path)], env=env, cwd=str(tmp_path),
                         capture_output=True, text=True, encoding="utf-8", timeout=120)
    assert run.returncode == 0, run.stderr[-2000:]
    done = json.loads(run.stdout.split("DONE", 1)[1])
    assert done == [["collected", "notes saved"], built]


def test_a_button_on_the_page_counts_as_a_person(host):  # noqa: F811
    build = pages(host, [])
    full_page(host, 30)
    with report_work.single_flight(host.SNAPSHOT_DIR), dashboard_publish.by_person():
        build(90, True, True)
    assert asked(host)["days"] == 90 and len(host.started) == 1 and report_work.outcome["requested"]
    assert '"state": "behind"' in host.DASHBOARD_PATH.read_text()  # and the page that is open says it has to wait
    build(30, True, True)
    assert not report_work.outcome["requested"]


def test_a_waiter_that_was_replaced_leaves_the_request_to_the_new_version(host, monkeypatch):  # noqa: F811
    monkeypatch.setattr(dashboard_publish, "_put_back", lambda *args: None)  # it was never taken
    use_plugin_data(host)
    passed = []
    host.generate_standalone_dashboard = pages(host, passed)
    dashboard_publish.request_refresh(host, 90)
    host.started.clear()
    install(host, "5.13.95")
    dashboard_publish.serve_request(host)
    assert passed == [] and asked(host)["days"] == 90
    assert [argv[1] for argv in host.started] == [str(host.CLAUDE_DIR / "installed/skills/token-optimizer/scripts/measure.py")]


@pytest.mark.parametrize("links", [True, False])
@pytest.mark.parametrize("newer", [None, 60])
def test_a_waiter_that_is_replaced_during_the_build_puts_the_request_back(host, monkeypatch, newer, links):  # noqa: F811
    def no_links(*args):
        raise OSError("this disk has no hard links")

    if not links:
        monkeypatch.setattr(dashboard_publish.os, "link", no_links)
    use_plugin_data(host)
    dashboard_publish.request_refresh(host, 90)
    host.started.clear()

    def build(**kwargs):
        install(host, "5.13.95")
        if newer:
            (host.SNAPSHOT_DIR / dashboard_publish.REQUEST).write_text(json.dumps({"at": time.time(), "days": newer, "quiet": False}))

    host.generate_standalone_dashboard = build
    dashboard_publish.serve_request(host)
    assert asked(host)["days"] == (newer or 90) and len(host.started) == 1


def test_a_request_that_comes_while_one_is_taken_stays(host, monkeypatch):  # noqa: F811
    path = host.SNAPSHOT_DIR / dashboard_publish.REQUEST
    path.write_text(json.dumps({"at": time.time(), "days": 30, "quiet": False}))
    load = json.load

    def slowly(handle):
        found = load(handle)
        path.write_text(json.dumps({"at": time.time(), "days": 90, "quiet": False}))
        return found

    monkeypatch.setattr(dashboard_publish.json, "load", slowly)
    assert dashboard_publish._take(host, time.time())["days"] == 30
    assert asked(host)["days"] == 90


def test_a_person_is_served_before_the_background(host):  # noqa: F811
    dashboard_publish.request_refresh(host, 90)
    dashboard_publish.request_refresh(host, 30, quiet=True)
    assert dashboard_publish._take(host, time.time())["days"] == 90
    assert dashboard_publish._take(host, time.time()) is None
    assert not list(host.SNAPSHOT_DIR.glob(".dash-*"))


def test_a_request_stays_good_for_as_long_as_its_waiter_waits(host, monkeypatch):  # noqa: F811
    passed = []
    host.generate_standalone_dashboard = pages(host, passed)
    dashboard_publish.request_refresh(host, 90)
    wait = report_work.single_flight

    @contextlib.contextmanager
    def for_hours(folder, wait_=wait, **kwargs):
        with wait_(folder, **kwargs) as held:
            now = time.time
            if kwargs.get("wait"):
                monkeypatch.setattr(dashboard_publish.time, "time", lambda: now() + 3 * 3600)
            yield held

    monkeypatch.setattr(report_work, "single_flight", for_hours)
    dashboard_publish.serve_request(host)
    assert passed == [90]


def test_an_old_request_nobody_waited_for_is_dropped(host):  # noqa: F811
    (host.SNAPSHOT_DIR / dashboard_publish.REQUEST).write_text(json.dumps({"at": time.time() - 7200, "days": 90, "quiet": False}))
    assert dashboard_publish._take(host, time.time()) is None


def test_a_look_at_the_queue_does_not_stop_the_waiter(host):  # noqa: F811
    from concurrent.futures import ThreadPoolExecutor
    passed = []
    host.generate_standalone_dashboard = pages(host, passed)
    dashboard_publish.request_refresh(host, 90)
    with ThreadPoolExecutor(1) as pool:
        with dashboard_publish._exclusive(host.SNAPSHOT_DIR / dashboard_publish.WAIT_LOCK, timeout=0) as looking:
            assert looking
            future = pool.submit(dashboard_publish.serve_request, host)
            time.sleep(0.1)
        future.result(timeout=10)
    assert passed == [90]


def test_waiting_does_not_use_up_the_time_of_the_build(host, monkeypatch):  # noqa: F811
    order = []
    monkeypatch.setattr(selfheal_guard, "start", lambda *args: order.append("limit starts"))
    monkeypatch.setattr(selfheal_guard, "finished", lambda *args: order.append("finished"))
    wait = report_work.single_flight

    @contextlib.contextmanager
    def noted(folder, **kwargs):
        with wait(folder, **kwargs) as held:
            order.append("report lock")
            yield held

    monkeypatch.setattr(report_work, "single_flight", noted)
    host.generate_standalone_dashboard = pages(host, [])
    dashboard_publish.request_refresh(host, 90)
    dashboard_publish.serve_request(host)
    assert order == ["report lock", "report lock", "limit starts", "finished"]


def test_the_early_page_is_never_without_its_note(tmp_path, monkeypatch):
    m = facade(tmp_path)
    m.DASHBOARD_PATH.write_text(page(20, "5.13.93", [3]))
    seen, swap = [], page_at_once.swap

    def look(tmp, path, *args):
        done = swap(tmp, path, *args)
        if str(path) == str(m.DASHBOARD_PATH):
            seen.append(m.DASHBOARD_PATH.read_text())
        return done

    monkeypatch.setattr(page_at_once, "swap", look)
    assert dashboard_publish.publish_headline(m, {"total_tokens": 30})
    assert seen and all("to-headline" in text and "location.reload" in text for text in seen)


@pytest.mark.parametrize("current_page", [False, True])
def test_days_chosen_on_a_first_install_are_kept(tmp_path, current_page):
    """A report is running: the waiter builds these days, and so does every later build. With
    a current page only a person may ask for another, so this also shows who is taken for one."""
    code = """
import sys
sys.path.insert(0, sys.argv[1])
import measure
from _measure import dashboard_publish, report_work
dashboard_publish._start_waiter = lambda *args: None
if sys.argv[2] == "True":
    measure.DASHBOARD_PATH.write_text("<html></html>")
    dashboard_publish.needs_headline = lambda facade: False
sys.argv = ["measure.py", "dashboard", "--days", "90", "--quiet"]
with report_work.single_flight(measure.SNAPSHOT_DIR) as held:
    assert held
    try:
        measure._dispatch_dashboard(["--days", "90", "--quiet"])
    except SystemExit:
        pass
from _measure import dashboard_history
print("KEPT", dashboard_history.load(measure.RUNTIME_DIR))
"""
    env = {key: value for key, value in os.environ.items() if not key.startswith(("CLAUDE", "TOKEN_OPTIMIZER", "CODEX"))}
    snap = tmp_path / "data"
    snap.mkdir()
    env.update(HOME=str(tmp_path), USERPROFILE=str(tmp_path), CLAUDE_CONFIG_DIR=str(tmp_path / ".claude"), TOKEN_OPTIMIZER_SNAPSHOT_DIR=str(snap),
               TOKEN_OPTIMIZER_INTERACTIVE="1", TOKEN_OPTIMIZER_RUNTIME="claude", PYTHONDONTWRITEBYTECODE="1")
    run = subprocess.run([sys.executable, "-c", code, str(SCRIPTS), str(current_page)], env=env, cwd=str(tmp_path),
                         capture_output=True, text=True, encoding="utf-8", timeout=120)
    assert "KEPT 90" in run.stdout, (run.stdout, run.stderr[-1500:])


def test_an_install_that_calls_itself_newer_does_not_start_itself(host):  # noqa: F811
    use_plugin_data(host)
    passed = []
    host.generate_standalone_dashboard = pages(host, passed)
    dashboard_publish.request_refresh(host, 90)
    host.started.clear()
    install(host, "5.13.95")
    host.__file__ = str(host.CLAUDE_DIR / "installed/skills/token-optimizer/scripts/measure.py")
    dashboard_publish.serve_request(host)
    assert passed == [90] and not host.started


def test_a_request_is_handed_over_once_and_keeps_its_age(host, monkeypatch):  # noqa: F811
    """The first waiter waited two hours. The next one must neither drop the request nor pass it on again."""
    use_plugin_data(host)
    path = host.SNAPSHOT_DIR / dashboard_publish.REQUEST
    path.write_text(json.dumps({"at": time.time() - 7200, "days": 90, "quiet": False}))
    monkeypatch.setenv(dashboard_publish.WAIT_ENV, str(time.time() - 7200))
    install(host, "5.13.95")
    dashboard_publish.serve_request(host)
    assert not host.started and path.is_file()
    (host.CLAUDE_DIR / "plugins/installed_plugins.json").unlink()
    passed = []
    host.generate_standalone_dashboard = pages(host, passed)
    monkeypatch.setenv(dashboard_publish.WAIT_ENV, str(time.time() - 7200))
    dashboard_publish.serve_request(host)
    assert passed == [90]


def test_the_waiter_of_the_newer_version_learns_when_the_wait_began(host, monkeypatch):  # noqa: F811
    use_plugin_data(host)
    dashboard_publish.request_refresh(host, 90)
    install(host, "5.13.95")
    begun = []
    monkeypatch.setattr(dashboard_publish, "_start_waiter", lambda facade, script, since="1": begun.append(since))
    before = time.time()
    dashboard_publish.serve_request(host)
    assert len(begun) == 1 and before <= begun[0] <= time.time()


def test_a_page_that_already_answers_is_not_marked_as_waiting(host, monkeypatch):  # noqa: F811
    def published(facade, script, since="1"):
        full_page(host, 90)  # the running report finishes at this very moment

    monkeypatch.setattr(dashboard_publish, "_start_waiter", published)
    dashboard_publish.request_refresh(host, 90)
    assert '"state": "behind"' not in host.DASHBOARD_PATH.read_text()


def test_a_finished_renewal_leaves_nothing_on_the_screen(tmp_path, monkeypatch):
    """Otherwise the next early page of this process says that a renewal runs, and nobody ends it."""
    m = facade(tmp_path)
    m.DASHBOARD_PATH.write_text(page(20, "5.13.93", [3]))
    shown = page_at_once.Shown([str(m.DASHBOARD_PATH)])
    monkeypatch.setattr(page_at_once, "_shown", shown)
    page_at_once.finish(m, shown, None)
    assert dashboard_publish.publish_headline(m, {"total_tokens": 30})
    assert '"state": "behind"' in m.DASHBOARD_PATH.read_text()
