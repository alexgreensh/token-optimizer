"""Dashboard refresh preserves a complete page through handoff and interruption."""

import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/token-optimizer/scripts"))
from _measure import dashboard_publish, report_work


PAGE = '<html><body><script>window.__TOKEN_DATA__ = %s;</script></body></html>'


def page(tokens, version, trend):
    return PAGE % json.dumps({"snapshot": {}, "savings": {"total_tokens": tokens},
                              "version": version, "trends": trend})


def facade(tmp_path):
    m = SimpleNamespace(DASHBOARD_PATH=tmp_path / "dashboard.html", RUNTIME_DIR=tmp_path,
                        TOKEN_OPTIMIZER_VERSION="5.13.94")
    m._dashboard_meta_path = lambda p: p.with_suffix(".meta.json")
    m._dashboard_on_disk_is_newer = lambda p: False
    m._write_dashboard_meta_atomic = lambda p, *, partial: p.write_text(
        json.dumps({"version": m.TOKEN_OPTIMIZER_VERSION, "shape": "refreshing" if partial else "full"}))
    m._dashboard_meta_is_fresh = lambda meta: meta == {"version": m.TOKEN_OPTIMIZER_VERSION, "shape": "full"}
    return m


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


def test_superseded_at_checkpoint_releases_the_report_lock(tmp_path, monkeypatch):
    m = facade(tmp_path)
    m.SNAPSHOT_DIR = tmp_path / "state"
    m.CLAUDE_DIR = tmp_path / "home"
    m._cleanup_quality_cache = lambda: None
    monkeypatch.setattr(report_work._compat, "facade", lambda: m)
    monkeypatch.setattr(report_work, "explicit_hook", lambda: False)
    registry = m.CLAUDE_DIR / "plugins" / "installed_plugins.json"
    registry.parent.mkdir(parents=True)
    install = tmp_path / "installed"
    script = install / "skills/token-optimizer/scripts/measure.py"
    script.parent.mkdir(parents=True)
    script.touch()
    passed = []

    @report_work.guarded
    def generate_standalone_dashboard():
        registry.write_text(json.dumps({"plugins": {"token-optimizer@test": [
            {"installPath": str(install), "version": "5.13.95"}]}}))
        report_work.checkpoint()
        passed.append(True)

    generate_standalone_dashboard()
    assert passed == []
    with report_work.single_flight(m.SNAPSHOT_DIR) as held:
        assert held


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


def test_waiting_child_takes_lock_after_holder_unwinds(tmp_path, monkeypatch):
    monkeypatch.setenv(dashboard_publish.WAIT_ENV, "1")
    state = SimpleNamespace(SNAPSHOT_DIR=tmp_path)
    ready = Event()

    def child():
        ready.set()
        with report_work.report_lock(state, "generate_standalone_dashboard") as held:
            return held

    with ThreadPoolExecutor(max_workers=1) as pool:
        with pytest.raises(RuntimeError), report_work.single_flight(tmp_path) as held:
            assert held
            future = pool.submit(child)
            assert ready.wait(timeout=5)
            assert not future.done()
            raise RuntimeError
        assert future.result(timeout=5)


def test_contender_requests_a_forced_refresh_and_returns_old_page(tmp_path, monkeypatch):
    m = facade(tmp_path)
    m.SNAPSHOT_DIR = tmp_path
    m.DASHBOARD_PATH.write_text(page(20, "5.13.93", [3]))
    m._dashboard_meta_path(m.DASHBOARD_PATH).write_text('{"version":"5.13.93","shape":"full"}')
    launched = []
    monkeypatch.setattr(dashboard_publish, "request_refresh", lambda facade, days: launched.append(days) or True)
    monkeypatch.delenv(dashboard_publish.WAIT_ENV, raising=False)
    monkeypatch.setattr(report_work._compat, "facade", lambda: m)
    monkeypatch.setattr(report_work, "explicit_hook", lambda: False)

    @report_work.guarded
    def generate_standalone_dashboard(days, quiet):
        pytest.fail("the contender entered the report")

    with report_work.single_flight(tmp_path) as held:
        assert held
        assert generate_standalone_dashboard(30, True) == str(m.DASHBOARD_PATH)
    assert launched == [30]
    # A current page needs no further background pass, however many sessions end meanwhile.
    m._write_dashboard_meta_atomic(m._dashboard_meta_path(m.DASHBOARD_PATH), partial=False)
    with report_work.single_flight(tmp_path):
        generate_standalone_dashboard(30, True)
        assert launched == [30]
        generate_standalone_dashboard(30, False)
    assert launched == [30, 30]


@pytest.mark.parametrize("published,since,builds", [("full", "1", False), ("refreshing", "1", True), ("full", "", True)])
def test_waiter_builds_only_when_the_report_it_followed_did_not_answer(tmp_path, monkeypatch, published, since, builds):
    m = facade(tmp_path)
    m.SNAPSHOT_DIR = tmp_path
    m.DASHBOARD_PATH.write_text(page(20, "5.13.94", [3]))
    m._write_dashboard_meta_atomic(m._dashboard_meta_path(m.DASHBOARD_PATH), partial=published != "full")
    monkeypatch.setenv(dashboard_publish.WAIT_ENV, "1")
    monkeypatch.setenv(dashboard_publish.SINCE_ENV, since)
    with report_work.report_lock(m, "generate_standalone_dashboard") as held:
        assert held is builds


def test_reused_compaction_results_belong_to_the_formula_files():
    import hashlib
    from _measure import autocompact_advice, earlier_compaction
    source = b"".join(Path(module.__file__).read_bytes() for module in (autocompact_advice, earlier_compaction))
    assert autocompact_advice.COMPACTION_FORMULA == hashlib.sha256(source).hexdigest()
