"""Codex skill use is not counted, so no Codex user is told their skills are unused.

The Codex parser returns an empty skills_used for every session. Read as a count,
that made every installed skill "not invoked", including one used in each session,
and the coach block offered them for archiving. Invented data.
"""
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / 'skills/token-optimizer/scripts'
sys.path.insert(0, str(SCRIPTS))

from _activity_fixtures import stamp_activity  # noqa: E402

SKILLS = ['alpha', 'beta', 'briefing', 'delta', 'gamma', 'omega', 'zeta']


@pytest.fixture(params=['codex', 'claude'])
def told(request, tmp_path, monkeypatch, capsys):
    """(runtime, trends data, coach block, trends text) for one session and seven installed skills."""
    import measure
    monkeypatch.setattr(measure, 'TRENDS_DB', tmp_path / 'trends.db')
    monkeypatch.setattr(measure, 'detect_runtime', lambda: request.param)
    components = {'skills': {'names': SKILLS, 'count': 7, 'tokens': 700, 'name_to_dir': {}}, 'mcp_tools': {}}
    monkeypatch.setattr(measure, 'measure_components', lambda: components)
    conn = measure._init_trends_db()
    conn.execute('INSERT INTO session_log (jsonl_path, date, input_tokens, output_tokens, message_count, skills_json) '
                 'VALUES (?, ?, 100, 20, 1, ?)',
                 ('s1', (datetime.now() - timedelta(days=2)).date().isoformat(), '{}'))
    stamp_activity(conn)
    conn.commit()
    conn.close()
    trends = measure._collect_trends_from_db(days=30)
    assert trends['session_count'] == 1
    monkeypatch.setattr(measure, '_collect_trends_data', lambda days=30, **kw: trends)
    capsys.readouterr()
    measure.usage_trends(days=30)
    return request.param, trends, measure.generate_coach_block(components=components, trends=trends), capsys.readouterr().out


def test_only_a_runtime_that_counts_skill_use_lists_unused_skills(told):
    runtime, trends, block, text = told
    if runtime == 'codex':
        assert trends['skills']['never_used'] == []
        assert trends['skills']['never_used_overhead'] == 0
        assert 'not invoked' not in (block or '')
        assert 'Never used' not in text
        assert 'No skill invocations found' not in text
        assert 'Skill use is not counted for Codex.' in text
    else:
        # Claude counts skill use, so an unused skill is still named.
        assert trends['skills']['never_used'] == SKILLS
        assert '7 skills not invoked' in block
        assert 'Never used' in text
        assert 'No skill invocations found in 1 session' in text
    assert trends['skills']['installed_count'] == 7
