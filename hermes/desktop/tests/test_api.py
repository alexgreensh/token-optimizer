import importlib.util
import json
from pathlib import Path
import tempfile
import time
import unittest

API = Path(__file__).resolve().parents[1] / 'plugins/token-optimizer-bar/dashboard/plugin_api.py'
spec = importlib.util.spec_from_file_location('desktop_bar_api', API)
api = importlib.util.module_from_spec(spec)
spec.loader.exec_module(api)

class StatusTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_home = api.HOME
        api.HOME = Path(self.tmp.name)
        (api.HOME / 'limit-watches').mkdir()
        self.state = api.HOME / 'limit-watches/account-limits.json'

    def tearDown(self):
        api.HOME = self.old_home
        self.tmp.cleanup()

    def test_quality_uses_installed_measure_locator(self):
        plugin = api.HOME / 'plugins/token-optimizer'
        plugin.mkdir(parents=True)
        measure = Path(__file__).resolve().parents[3] / 'skills/token-optimizer/scripts/measure.py'
        self.assertTrue(measure.is_file())
        (plugin / 'measure-path').write_text(str(measure))
        result = api.status({'context_used': 10000, 'context_max': 100000})
        self.assertIsNotNone(result['quality'])

    def test_reset_marks_old_window_stale(self):
        now = time.time()
        self.state.write_text(json.dumps({
            'openai-codex': {'windows': {'Session': {'used': 92, 'checked_at': now - 10, 'reset': now - 1}}},
            'anthropic': {'windows': {'Current session': {'used': 80, 'checked_at': now - 10, 'reset': now - 1}}},
        }))
        result = api.status({})['limits']
        self.assertTrue(result['openai-codex']['five_hour']['stale'])
        self.assertTrue(result['anthropic']['five_hour']['stale'])
        self.state.write_text(json.dumps({'anthropic': {'windows': {'Current session': {'used': 2, 'checked_at': now, 'reset': now + 3600}}}}))
        self.assertFalse(api.status({})['limits']['anthropic']['five_hour']['stale'])

    def test_missing_and_bad_context(self):
        result = api.status({'context_used': 'invalid', 'context_max': 0})
        self.assertIsNone(result['quality'])
        self.assertEqual(result['limits'], {})

    def test_account_exact_match_freshness_and_no_private_fields(self):
        now = time.time()
        self.state.write_text(json.dumps({
            'openai-codex': {'windows': {'Session': {'used': 25, 'checked_at': now, 'reset': now + 60}, 'Weekly': {'used': 40, 'checked_at': now - 1800}}},
            '_activity': {'counters': {'session-1|model-1|openai-codex|endpoint': {}}},
            '_private': {'token': 'private-value'},
        }))
        result = api.status({'session_id': 'session-1', 'model': 'model-1'})
        self.assertEqual(result['provider'], 'openai-codex')
        self.assertFalse(result['limits']['openai-codex']['five_hour']['stale'])
        self.assertTrue(result['limits']['openai-codex']['weekly']['stale'])
        self.assertNotIn('private-value', json.dumps(result))
        self.assertIsNone(api.status({'session_id': 'session-1', 'model': 'other'})['provider'])

    def test_focused_session_details_are_scoped_and_read_only(self):
        import sqlite3
        db = sqlite3.connect(api.HOME / 'state.db')
        db.execute('CREATE TABLE sessions (id TEXT PRIMARY KEY, started_at REAL, tool_call_count INTEGER, git_branch TEXT)')
        db.execute('INSERT INTO sessions VALUES (?, ?, ?, ?)', ('wanted', 123.0, 7, 'feature'))
        db.execute('INSERT INTO sessions VALUES (?, ?, ?, ?)', ('other', 456.0, 99, 'private-branch'))
        db.commit()
        db.close()
        result = api.status({'session_id': 'wanted'})
        self.assertEqual(result['session_details'], {'started_at': 123.0, 'tool_calls': 7, 'branch': 'feature'})
        self.assertNotIn('private-branch', json.dumps(result))
        self.assertIsNone(api.status({'session_id': 'missing'})['session_details'])

    def test_checkpoint_is_scoped_to_focused_session(self):
        import os
        directory = api.HOME / 'token-optimizer/checkpoints'
        directory.mkdir(parents=True)
        for name, stamp in [('wanted-20261130-010000-a.md', 100), ('wanted-20261130-020000-b.md', 200), ('wanted-other-20261130-030000.md', 900), ('other-20261130-040000.md', 999)]:
            file = directory / name
            file.write_text('private checkpoint content')
            os.utime(file, (stamp, stamp))
        result = api.status({'session_id': 'wanted'})
        self.assertEqual(result['checkpoint_at'], 200)
        self.assertNotIn('private checkpoint content', json.dumps(result))
        self.assertIsNone(api.status({'session_id': '../other'})['checkpoint_at'])

    def test_checkpoint_recovery_is_bounded_to_exact_session_and_never_follows_symlinks(self):
        directory = api.HOME / 'token-optimizer/checkpoints'
        directory.mkdir(parents=True)
        (directory / 'wanted-20261130-010000-a.md').write_text('# Checkpoint\n\nResume the task safely.')
        (directory / 'other-20261130-020000.md').write_text('OTHER PRIVATE DATA')
        (directory / 'wanted-20261130-030000.md').symlink_to(directory / 'other-20261130-020000.md')
        response = api.checkpoint_recovery({'session_id': 'wanted'})
        self.assertIn('Resume the task safely.', response['text'])
        self.assertNotIn('OTHER PRIVATE DATA', response['text'])
        self.assertIsNone(api.checkpoint_recovery({'session_id': '../other'})['text'])
        self.assertIsNone(api.checkpoint_recovery({'session_id': 'missing'})['text'])
        checkpoint = directory / 'wanted-20261130-010000-a.md'
        checkpoint.write_text('# Checkpoint\nNo transcript data available')
        self.assertIsNone(api.checkpoint_recovery({'session_id': 'wanted'})['text'])
        checkpoint.write_text('x' * 65537)
        self.assertIsNone(api.checkpoint_recovery({'session_id': 'wanted'})['text'])

    def test_savings_reads_existing_engine_and_exposes_only_summary(self):
        plugin = api.HOME / 'plugins/token-optimizer'
        plugin.mkdir(parents=True)
        engine = api.HOME / 'engine'
        engine.mkdir()
        script = engine / 'measure.py'
        script.write_text("import os,json; assert 'PYTHONPATH' not in os.environ; print(json.dumps({'savings_state':'fresh','savings':{'total_30d_tokens':1234,'total_30d_measured_tokens':1000,'computed_at':100,'private':'SECRET'},'session_id':'private'}))")
        (plugin / 'measure-path').write_text(str(script))
        result = api.status({'session_id': 'wanted'})
        self.assertEqual(result['savings']['total_30d_tokens'], 1234)
        self.assertEqual(result['savings']['total_30d_measured_tokens'], 1000)
        self.assertNotIn('SECRET', json.dumps(result))
        script.write_text("import json; print(json.dumps({'savings_state':'fresh','savings':{'total_30d_tokens':0,'total_30d_measured_tokens':0}}))")
        api._savings_snapshot.cache_clear()
        self.assertIsNone(api.status({'session_id': 'wanted'})['savings'])
        script.write_text("print('[]')")
        api._savings_snapshot.cache_clear()
        self.assertIsNone(api.status({'session_id': 'wanted'})['savings'])
        script.write_text("raise SystemExit(1)")
        api._savings_snapshot.cache_clear()
        self.assertIsNone(api.status({'session_id': 'wanted'})['savings'])
        self.assertIsNone(api.status({'session_id': '../wanted'})['savings'])

    def test_session_savings_survive_empty_measured_total(self):
        plugin = api.HOME / 'plugins/token-optimizer'
        plugin.mkdir(parents=True)
        script = api.HOME / 'measure.py'
        script.write_text("import json; print(json.dumps({'savings_state':'stale','savings':{'session_tokens':42,'total_30d_tokens':42,'total_30d_measured_tokens':0}}))")
        (plugin / 'measure-path').write_text(str(script))
        result = api.status({'session_id': 'wanted'})['savings']
        self.assertIsNotNone(result)
        self.assertEqual(result['session_tokens'], 42)
        self.assertEqual(result['state'], 'stale')
        script.write_text("import json; print(json.dumps({'savings_state':'fresh','savings':{'session_tokens':-1,'total_30d_tokens':42,'total_30d_measured_tokens':0}}))")
        api._savings_snapshot.cache_clear()
        self.assertIsNone(api.status({'session_id': 'wanted'})['savings']['session_tokens'])

    def test_malformed_collector(self):
        self.state.write_text('{')
        self.assertEqual(api.status({})['limits'], {})

if __name__ == '__main__':
    unittest.main()
