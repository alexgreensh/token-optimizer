"""Prompt-cache segment of the terminal status line: right or absent, never wrong."""
import json
import os
import re
import shutil
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
STATUSLINE = REPO / 'skills/token-optimizer/scripts/statusline.js'
NODE = shutil.which('node')
pytestmark = pytest.mark.skipif(NODE is None, reason='node unavailable')

_ANSI = re.compile(r'\x1b\[[0-9;]*m')


def run(tmp_path, cache, refresh=None, **env_extra):
    home = tmp_path / 'home'
    (home / '.claude').mkdir(parents=True, exist_ok=True)
    if refresh is not None:
        (home / '.claude/settings.json').write_text(json.dumps({'statusLine': {'refreshInterval': refresh}}))
    env = {k: v for k, v in os.environ.items()
           if k not in ('COLUMNS', 'CLAUDE_CONFIG_DIR', 'CLAUDE_PLUGIN_DATA', 'TOKEN_OPTIMIZER_PLUGIN_DATA',
                        'TOKEN_OPTIMIZER_STATUS_BAR_SIZE', 'TOKEN_OPTIMIZER_STATUS_CACHE')}
    env.update(HOME=str(home), USERPROFILE=str(home), TZ='UTC',
               TOKEN_OPTIMIZER_SNAPSHOT_DIR=str(tmp_path / 'snap'), **env_extra)
    payload = {'session_id': 'abcdef123', 'model': {'display_name': 'Test'},
               'workspace': {'current_dir': str(home)}}
    if cache is not None:
        payload['prompt_cache'] = cache
    out = subprocess.run([NODE, str(STATUSLINE)], input=json.dumps(payload), capture_output=True,
                         text=True, encoding='utf-8', env=env, timeout=60)
    assert out.returncode == 0, out.stderr
    return out.stdout


def segment(raw):
    found = re.search(r'cache [^|\n]+', _ANSI.sub('', raw))
    return found.group(0).strip() if found else None


def warm(left, ttl='1h', **over):
    return {'warm': True, 'ttl': ttl, 'expires_at': int(time.time() + left), **over}


def test_minutes_only_with_a_refresh_interval(tmp_path):
    # 2530s = 42m10s: floors to 42 and has 10s of slack for a slow run.
    assert segment(run(tmp_path, warm(2530), refresh=30)) == 'cache 42m'
    assert segment(run(tmp_path, warm(40), refresh=30)) == 'cache <1m'


@pytest.mark.parametrize('refresh', [None, 0, 61, 'x'])
def test_clock_time_when_the_line_can_freeze(tmp_path, refresh):
    cache = warm(2530)
    when = datetime.fromtimestamp(cache['expires_at'], timezone.utc)
    expected = f"cache until {when.hour % 12 or 12}:{when.minute:02d}{'p' if when.hour >= 12 else 'a'}"
    assert segment(run(tmp_path, cache, refresh=refresh)) == expected


def test_cold_after_expiry_even_if_warm_is_stale(tmp_path):
    for flag in (True, False):
        raw = run(tmp_path, warm(-5, warm=flag))
        assert segment(raw) == 'cache cold' and '\x1b[31mcache cold' in raw


@pytest.mark.parametrize('left,ttl,color', [
    (2530, '1h', '38;5;245'), (300, '1h', '33'),
    # 5-minute cache: yellow under 2 minutes, else a fresh one would always be yellow.
    (200, '5m', '38;5;245'), (60, '5m', '33'),
])
def test_color_by_ttl(tmp_path, left, ttl, color):
    assert f'\x1b[{color}mcache' in run(tmp_path, warm(left, ttl))


@pytest.mark.parametrize('cache', [
    None, {}, 'warm', [],
    {'warm': True, 'ttl': '1h', 'expires_at': None},
    {'warm': True, 'ttl': '1h', 'expires_at': 'soon'},
    {'warm': True, 'ttl': '1h', 'expires_at': 0},
    {'warm': True, 'expires_at': 'FUTURE'},
    {'warm': True, 'ttl': '24h', 'expires_at': 'FUTURE'},
    {'warm': True, 'ttl': 'constructor', 'expires_at': 'FUTURE'},
    {'warm': False, 'ttl': '1h', 'expires_at': 'FUTURE'},
    {'ttl': '1h', 'expires_at': 'FUTURE'},
    {'warm': True, 'ttl': '5m', 'expires_at': 'FUTURE'},   # 30 min left on a 5-minute cache
    {'warm': True, 'ttl': '1h', 'expires_at': 'MILLIS'},   # wrong unit
    {'warm': True, 'ttl': '1h', 'expires_at': 'LASTWEEK'},
])
def test_unknown_or_impossible_renders_nothing(tmp_path, cache):
    if isinstance(cache, dict):
        swap = {'FUTURE': int(time.time()) + 1800, 'MILLIS': int(time.time() * 1000) + 1800000,
                'LASTWEEK': int(time.time()) - 7 * 86400}
        cache = {k: swap.get(v, v) if isinstance(v, str) else v for k, v in cache.items()}
    assert segment(run(tmp_path, cache)) is None


@pytest.mark.parametrize('off', ['0', 'off', 'FALSE', 'no'])
def test_off_switch(tmp_path, off):
    assert segment(run(tmp_path, warm(2530), TOKEN_OPTIMIZER_STATUS_CACHE=off)) is None


@pytest.mark.parametrize('left,shown', [(2530, False), (310, False), (200, True), (-5, True)])
def test_slim_shows_it_only_when_it_needs_attention(tmp_path, left, shown):
    raw = run(tmp_path, warm(left), TOKEN_OPTIMIZER_STATUS_BAR_SIZE='slim')
    assert '\n' not in raw
    assert (segment(raw) is not None) is shown


def test_absent_field_leaves_the_line_byte_identical_to_off(tmp_path):
    assert run(tmp_path, None) == run(tmp_path, warm(2530), TOKEN_OPTIMIZER_STATUS_CACHE='0')
