"""A read-only bar poll writes no file."""
import json
import os

import pytest

from test_status_bar_command import sb, SID_A, _three_day_fixture  # noqa: F401


class refresh:
    """The modules of the loaded `measure`: the sb fixture imports it fresh for each test."""
    def __getattr__(self, name):
        from _measure import status_bar_refresh
        return getattr(status_bar_refresh, name)


refresh = refresh()


def files(sb):
    root = sb._status_bar_dir()
    return {p.name: (p.stat().st_mtime_ns, p.read_bytes()) for p in root.glob('*') if p.is_file()} if root.is_dir() else {}


@pytest.fixture
def poll(sb, monkeypatch):
    _three_day_fixture(sb)
    monkeypatch.setattr(sb, 'spawn_detached', lambda *a, **k: None)
    monkeypatch.setenv('TOKEN_OPTIMIZER_STATUS_BAR_READ_ONLY', '1')
    return monkeypatch


def test_the_session_cache_is_not_written(sb, poll):
    before = files(sb)
    out = refresh.for_session(sb, SID_A, {'unit': 'tokens'})
    # Session A's measured rows inside 30 days: 1,000 + 2,000 + 3,000 and 600 - 100 compressed.
    assert out['session_tokens'] == 6500
    assert files(sb) == before
    poll.delenv('TOKEN_OPTIMIZER_STATUS_BAR_READ_ONLY')
    refresh.for_session(sb, SID_A, {'unit': 'tokens'})
    assert files(sb) != before, 'a normal bar still caches'


def test_a_busy_database_does_not_rewrite_or_restamp_the_cache(sb, poll):
    path = refresh._session_path(sb, SID_A)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({'session_tokens': 7, 'session_usd': .1}), encoding='utf-8')
    os.utime(path, (1_000_000_000, 1_000_000_000))
    before = files(sb)

    def busy():
        raise OSError('busy')
    poll.setattr(sb, '_open_trends_db_readonly', busy)
    assert refresh.for_session(sb, SID_A, {})['session_tokens'] == 7
    assert files(sb) == before


def test_an_old_cache_is_shown_without_being_seeded(sb, poll):
    root = sb._status_bar_dir()
    root.mkdir(parents=True, exist_ok=True)
    (root / 'old.json').write_text(json.dumps({'savings': {}, 'computed_at': 5}), encoding='utf-8')
    before = files(sb)
    assert refresh.seed_legacy(sb, SID_A)['stale'] is True
    assert files(sb) == before


def test_the_compaction_count_leaves_no_memo(sb, poll, tmp_path):
    log = tmp_path / 'log.jsonl'
    log.write_text('{"type": "system", "subtype": "compact_boundary"}\n', encoding='utf-8')
    before = files(sb)
    assert sb._status_bar_compactions(log, SID_A) == 1
    assert files(sb) == before
