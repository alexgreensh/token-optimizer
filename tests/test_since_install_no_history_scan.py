"""The since-install card never shows cache rebuilds, so it must not read every
transcript since the install to find them. On a large history that scan was the
largest single part of a dashboard build."""
import pytest

from test_since_install_all_in import m, _install

HEALTH = {"available": True, "rebuild": {
    "events": 4, "tokens": 200_000, "sessions": 3, "ttl_seconds": 3600, "cost_usd": 1.5,
    "write_usd": 1.6, "read_instead_usd": 0.1, "tokens_by_class": {"cache_write_1h": 200_000}}}


def _count_scans(m, monkeypatch):
    windows = []
    monkeypatch.setattr(m, "_cache_ttl_waste_cached",
                        lambda days=None, fresh=None: windows.append(days) or HEALTH)
    return windows


def test_the_since_install_card_does_not_scan_the_history(m, monkeypatch):
    _install(m, 200)
    windows = _count_scans(m, monkeypatch)
    assert m._savings_since_install() is not None
    assert windows == []


def test_the_30_day_page_still_scans_and_shows_its_rebuilds(m, monkeypatch):
    _install(m, 200)
    windows = _count_scans(m, monkeypatch)
    m._savings_since_install()  # the switch must not stay on afterwards
    drop = m._get_merged_savings(days=30)["cache_drop"]
    assert windows == [30]
    assert (drop["est_drops"], drop["cost_saved_usd"]) == (4, 1.5)


def test_the_since_install_card_is_the_same_with_and_without_the_scan(m, monkeypatch):
    from contextlib import nullcontext
    from _measure import config_cache
    _install(m, 200)
    windows = _count_scans(m, monkeypatch)
    skipped = m._savings_since_install()
    monkeypatch.setattr(config_cache, "skip_cache_scan", nullcontext)
    scanned = m._savings_since_install()
    assert len(windows) == 1 and windows[0] >= 200
    assert scanned == skipped


def test_the_switch_goes_off_after_a_failure():
    from _measure import config_cache, savings_story

    def fail(**kwargs):
        raise RuntimeError("failure")
    with pytest.raises(RuntimeError):
        savings_story.since_install_summary(fail, 200)
    assert config_cache.cache_scan_skipped() is False
