"""Dashboard refresh preserves a complete page through handoff and interruption."""

import contextlib
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "skills/token-optimizer/scripts"
sys.path.insert(0, str(SCRIPTS))
from _measure import dashboard_publish, page_at_once, report_work, selfheal_guard  # noqa: E402


PAGE = '<html><body><script>window.__TOKEN_DATA__ = %s;</script></body></html>'


def page(tokens, version, trend):
    return PAGE % json.dumps({"snapshot": {}, "savings": {"total_tokens": tokens},
                              "version": version, "trends": trend})


def facade(tmp_path):
    m = SimpleNamespace(DASHBOARD_PATH=tmp_path / "dashboard.html", RUNTIME_DIR=tmp_path, SNAPSHOT_DIR=tmp_path,
                        TOKEN_OPTIMIZER_VERSION="5.13.94", TRENDS_DB=tmp_path / "trends.db",
                        CLAUDE_DIR=tmp_path / "home", detect_runtime=lambda: "claude")
    m._dashboard_meta_path = lambda p: p.with_suffix(".meta.json")
    m._dashboard_on_disk_is_newer = lambda p: False
    m._write_dashboard_meta_atomic = lambda p, *, partial=False, days=None: p.write_text(
        json.dumps({"version": m.TOKEN_OPTIMIZER_VERSION, "shape": "refreshing" if partial else "full", "days": days}))
    m._dashboard_meta_is_fresh = lambda meta: (meta["version"], meta["shape"]) == (m.TOKEN_OPTIMIZER_VERSION, "full")
    m._cleanup_quality_cache = lambda: None
    m._dashboard_selfheal_build_lock = lambda: contextlib.nullcontext(True)
    return m


@pytest.fixture
def host(tmp_path, monkeypatch):
    m = facade(tmp_path)
    monkeypatch.setattr(report_work._compat, "facade", lambda: m)
    monkeypatch.setattr(report_work, "explicit_hook", lambda: False)
    monkeypatch.setattr(selfheal_guard, "start", lambda *args: None)
    monkeypatch.delenv(dashboard_publish.WAIT_ENV, raising=False)
    m.started = []
    m.subprocess = SimpleNamespace(DEVNULL=None, Popen=lambda argv, **kw: m.started.append(argv))
    m.sys, m.__file__, m._NO_WINDOW = sys, "measure.py", 0
    return m


def install(m, version, marketplace="alexgreensh-token-optimizer"):
    """A newer version in Claude Code's list of plugins, and this one using the plugin's data folder."""
    root = m.CLAUDE_DIR / "installed"
    script = root / "skills/token-optimizer/scripts/measure.py"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.touch()
    registry = m.CLAUDE_DIR / "plugins" / "installed_plugins.json"
    registry.parent.mkdir(parents=True, exist_ok=True)
    registry.write_text(json.dumps({"plugins": {"token-optimizer@" + marketplace: [
        {"installPath": str(root), "version": version}]}}))


def use_plugin_data(m):
    m.SNAPSHOT_DIR = m.CLAUDE_DIR / "plugins/data/token-optimizer-alexgreensh-token-optimizer/data"
    m.SNAPSHOT_DIR.mkdir(parents=True)


def test_partial_preserves_prior_sections_and_full_replaces_them(tmp_path):
    m = facade(tmp_path)
    m.DASHBOARD_PATH.write_text(page(20, "5.13.93", [3]))
    m._dashboard_meta_path(m.DASHBOARD_PATH).write_text('{"version":"5.13.93","shape":"full"}')
    assert dashboard_publish.needs_headline(m)
    assert dashboard_publish.publish_headline(m, {"total_tokens": 30})
    for path in dashboard_publish.paths(m):
        partial = path.read_text()
        assert '"total_tokens": 30' in partial
        assert '"trends": [3]' in partial
        assert 'previous build' in partial
        assert '</body></html>' in partial
    assert dashboard_publish.needs_headline(m)
    assert dashboard_publish.publish(m, page(31, "5.13.94", [4]))
    assert not dashboard_publish.needs_headline(m)
    assert m.DASHBOARD_PATH.read_text().endswith(page(31, "5.13.94", [4]))


def test_missing_or_damaged_page_is_never_published_as_partial(tmp_path):
    m = facade(tmp_path)
    assert not dashboard_publish.publish_headline(m, {"total_tokens": 30})
    assert not m.DASHBOARD_PATH.exists()
    m.DASHBOARD_PATH.write_text("damaged")
    assert not dashboard_publish.publish_headline(m, {"total_tokens": 30})
    assert m.DASHBOARD_PATH.read_text() == "damaged"


def pages(m, passed):
    @report_work.guarded
    def generate_standalone_dashboard(days=None, quiet=None, force=None):
        report_work.checkpoint()
        passed.append(days)
        return "new page"
    return generate_standalone_dashboard


def test_a_replaced_version_stops_and_says_so(host, capsys):
    use_plugin_data(host)
    host.DASHBOARD_PATH.write_text(page(20, "5.13.94", [3]))
    install(host, "5.13.95")
    passed = []
    assert pages(host, passed)(90, False) == str(host.DASHBOARD_PATH)
    assert passed == [] and report_work.outcome["replaced"]
    said = capsys.readouterr().err
    assert "5.13.95 is installed" in said and "Restart the session" in said
    with report_work.single_flight(host.SNAPSHOT_DIR) as held:
        assert held


@pytest.mark.parametrize("change", [
    lambda m: setattr(m, "detect_runtime", lambda: "codex"),
    lambda m: setattr(m, "SNAPSHOT_DIR", m.RUNTIME_DIR / "own"),
    lambda m: install(m, "5.13.94"),
])
def test_an_install_that_never_writes_this_page_does_not_stop_it(host, change):
    use_plugin_data(host)
    install(host, "5.13.95")
    change(host)
    passed = []
    assert pages(host, passed)(30, True) == "new page"
    assert passed == [30]


def test_a_session_that_ends_keeps_its_notes_after_an_update(host):
    """Only the page is left to the newer version. Audits write their own file and go on too."""
    use_plugin_data(host)
    host.DASHBOARD_PATH.write_text(page(20, "5.13.94", [3]))
    install(host, "5.13.95")
    done, passed = [], []

    @report_work.guarded
    def _run_session_end_flush_worker():
        report_work.checkpoint()
        done.append("collected")
        pages(host, passed)(None, True)
        report_work.checkpoint()
        done.append("notes saved")

    @report_work.guarded
    def generate_dashboard():
        report_work.checkpoint()
        done.append("audit written")

    _run_session_end_flush_worker()
    generate_dashboard()
    assert done == ["collected", "notes saved", "audit written"] and passed == []


def test_newer_page_wins_at_publication(tmp_path):
    m = facade(tmp_path)
    newer = "<!--to-writer:5.13.95-->" + page(40, "5.13.95", [5])
    m.DASHBOARD_PATH.write_text(newer)
    with pytest.raises(dashboard_publish.Superseded):
        dashboard_publish.publish(m, page(31, "5.13.94", [4]))
    assert m.DASHBOARD_PATH.read_text() == newer
    assert list(tmp_path.glob(".dash-*.tmp")) == []


class HookTimeout(BaseException):
    pass


@pytest.mark.parametrize("failure", [RuntimeError, HookTimeout])
def test_interrupted_replace_keeps_partial_and_retry_finishes(tmp_path, monkeypatch, failure):
    m = facade(tmp_path)
    m.DASHBOARD_PATH.write_text(page(20, "5.13.93", [3]))
    assert dashboard_publish.publish_headline(m, {"total_tokens": 30})
    partial = m.DASHBOARD_PATH.read_text()

    def interrupt(*args):
        raise failure

    with monkeypatch.context() as patch:
        patch.setattr(dashboard_publish.page_at_once, "swap", interrupt)
        with pytest.raises(failure):
            dashboard_publish.publish(m, page(31, "5.13.94", [4]))
    assert m.DASHBOARD_PATH.read_text() == partial
    assert dashboard_publish.needs_headline(m)
    assert dashboard_publish.publish(m, page(31, "5.13.94", [4]))


def test_the_early_page_moves_on_to_the_full_one(tmp_path, monkeypatch):
    m = facade(tmp_path)
    m.DASHBOARD_PATH.write_text(page(20, "5.13.93", [3]))
    assert dashboard_publish.publish_headline(m, {"total_tokens": 30})
    alone = m.DASHBOARD_PATH.read_text()
    assert '"state": "behind"' in alone and "location.reload" in alone  # nobody is waiting at a terminal
    shown = page_at_once.Shown([str(m.DASHBOARD_PATH)])
    monkeypatch.setattr(page_at_once, "_shown", shown)
    os.utime(m.DASHBOARD_PATH, (1, 1))
    assert dashboard_publish.publish_headline(m, {"total_tokens": 31})
    assert '"state": "running"' in m.DASHBOARD_PATH.read_text()
    assert not shown.renewed()  # the early page is not the end of the renewal
    shown.note("failed")
    assert '"state": "failed"' in m.DASHBOARD_PATH.read_text()


def asked(m):
    return json.loads((m.SNAPSHOT_DIR / dashboard_publish.REQUEST).read_text())


def full_page(m, days):
    m.DASHBOARD_PATH.write_text(page(20, "5.13.94", [3]))
    m._write_dashboard_meta_atomic(m._dashboard_meta_path(m.DASHBOARD_PATH), days=days)


def test_a_busy_report_gets_one_request_behind_it(host):
    build = pages(host, [])
    full_page(host, 30)
    with report_work.single_flight(host.SNAPSHOT_DIR):
        assert build(30, True) == str(host.DASHBOARD_PATH)
        assert host.started == []  # sessions that end meanwhile need no report of their own
        build(90, False)
        assert len(host.started) == 1 and asked(host)["days"] == 90
        host.DASHBOARD_PATH.unlink()
        build(30, True)
        assert asked(host)["days"] == 90  # a background request leaves the person's choice alone
        assert json.loads((host.SNAPSHOT_DIR / dashboard_publish.QUIET_REQUEST).read_text())["days"] == 30
        build(60, False)
        assert asked(host)["days"] == 60  # and a later choice replaces an earlier one


def test_a_waiter_that_waits_already_gets_the_new_days(host):
    with dashboard_publish._exclusive(host.SNAPSHOT_DIR / dashboard_publish.WAIT_LOCK, timeout=0) as mine:
        assert mine
        assert dashboard_publish.request_refresh(host, 90)
    assert host.started == [] and asked(host)["days"] == 90


def test_a_resting_background_build_is_not_started_by_a_quiet_request(host):
    (host.SNAPSHOT_DIR / selfheal_guard.BACKOFF_NAME).write_text("memory")
    assert not dashboard_publish.request_refresh(host, 30, quiet=True)
    assert host.started == []
    assert dashboard_publish.request_refresh(host, 30)
    assert len(host.started) == 1


def test_the_waiter_builds_what_was_asked_after_the_report_ends(host):
    passed = []
    build = pages(host, passed)
    host.generate_standalone_dashboard = build
    finished = []
    host.DASHBOARD_PATH.write_text(page(20, "5.13.93", [3]))
    with pytest.MonkeyPatch.context() as patch, ThreadPoolExecutor(max_workers=1) as pool:
        patch.setattr(selfheal_guard, "finished", lambda *args: finished.append(True))
        with pytest.raises(RuntimeError), report_work.single_flight(host.SNAPSHOT_DIR) as held:
            assert held
            dashboard_publish.request_refresh(host, 30)
            future = pool.submit(dashboard_publish.serve_request, host)
            until = time.monotonic() + 5
            while not dashboard_publish.queued(host) and time.monotonic() < until:
                time.sleep(0.01)
            dashboard_publish.request_refresh(host, 90)
            assert not future.done() and passed == []
            raise RuntimeError  # the report crashes: the waiter still gets its turn
        assert future.result(timeout=10) == "new page"
    assert passed == [90] and finished == [True]
    assert not (host.SNAPSHOT_DIR / dashboard_publish.REQUEST).exists()
    assert not dashboard_publish.waiting()


@pytest.mark.parametrize("days,quiet,before,resting,builds", [
    (30, True, False, False, False),   # the report it followed made this very page
    (90, False, False, False, True),   # other days than that page shows
    (30, False, True, False, True),    # the page is older than the request
    (90, True, False, True, False),    # the build it followed was stopped and rests
    (90, False, False, True, True),    # a person asked
])
def test_when_the_waiter_builds(host, days, quiet, before, resting, builds):
    passed = []
    host.generate_standalone_dashboard = pages(host, passed)
    (host.SNAPSHOT_DIR / dashboard_publish.REQUEST).write_text(
        json.dumps({"at": time.time() - 60, "days": days, "quiet": quiet}))
    full_page(host, 30)
    if before:
        os.utime(host.DASHBOARD_PATH, (1, 1))
    if resting:
        (host.SNAPSHOT_DIR / selfheal_guard.BACKOFF_NAME).write_text("time")
    dashboard_publish.serve_request(host)
    assert passed == ([days] if builds else [])


def test_the_waiter_holds_the_lock_of_a_background_build(host):
    order = []

    @contextlib.contextmanager
    def lock():
        order.append("lock")
        yield len(order) > 2  # another background build has it at first
        order.append("free")

    host._dashboard_selfheal_build_lock = lock
    host.generate_standalone_dashboard = lambda **kw: order.append("build")
    dashboard_publish.request_refresh(host, 30)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(dashboard_publish.time, "sleep", lambda _: None)
        dashboard_publish.serve_request(host)
    assert order == ["lock", "free", "lock", "build", "free"]


def test_reused_compaction_results_belong_to_the_formula_files():
    import hashlib
    from _measure import autocompact_advice, earlier_compaction
    source = b"".join(Path(module.__file__).read_bytes() for module in (autocompact_advice, earlier_compaction))
    assert autocompact_advice.COMPACTION_FORMULA == hashlib.sha256(source).hexdigest()
