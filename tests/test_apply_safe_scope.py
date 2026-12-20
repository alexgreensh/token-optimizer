"""Cleanup can only change the objects selected in a fresh preview."""
import json
import os
import sqlite3
import subprocess
import time
from datetime import datetime, timezone
import sys
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / 'skills/token-optimizer/scripts'
sys.path.insert(0, str(SCRIPTS))
import measure
from _measure import apply_safe, cleanup_targets as targets, session_cleanup


@pytest.mark.parametrize('key', ['runtime', 'profile', 'project', 'path', 'sha256', 'identity'])
def test_approval_binds_target(key):
    item = {'id': 'unused_mcp:lab', 'kind': 'unused_mcp', 'target_scope': {key: 'before'}}
    token = apply_safe.plan_token([item])
    item['target_scope'][key] = 'after'
    assert token != apply_safe.plan_token([item])


def test_pending_without_intent_is_retryable(tmp_path):
    facade = SimpleNamespace(SNAPSHOT_DIR=tmp_path, Path=Path, _is_foreign_runtime=lambda: False,
                             SETTINGS_PATH=tmp_path / 'settings.json', _settings_lock=lambda **kw: nullcontext(True))
    facade.SETTINGS_PATH.write_text('{}')
    backup = tmp_path / 'apply-safe-backups' / 'settings.json'
    backup.parent.mkdir()
    backup.write_text('{}')
    apply_safe._append_receipt(facade, dict(receipt_id='r', status='pending',
        backup_path=str(backup), selected_ids=['unused_mcp:lab'], items=[]))
    assert not apply_safe.undo(facade, 'r')['ok']
    assert not any(row.get('undo_of') and row.get('ok') for row in apply_safe._receipts(facade))


def test_process_selection_never_ignores_pid():
    with pytest.raises((ValueError, SystemExit)):
        measure._parse_kill_stale_args(['kill-stale', '--pid', '123'])


@pytest.fixture
def profile(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    root = tmp_path / 'custom account'
    (root / 'skills').mkdir(parents=True)
    (root / 'settings.json').write_text('{"mcpServers":{"lab":{"command":"worker"}}}')
    monkeypatch.setenv('CLAUDE_CONFIG_DIR', str(root))
    monkeypatch.setattr(measure, 'CLAUDE_DIR', root)
    monkeypatch.setattr(measure, 'HOME', tmp_path)
    monkeypatch.setattr(measure, 'SETTINGS_PATH', root / 'settings.json')
    monkeypatch.setattr(measure, 'SNAPSHOT_DIR', root / 'snap')
    monkeypatch.setattr(measure, 'detect_runtime', lambda: 'claude')
    monkeypatch.setattr(measure, 'estimate_tokens_from_frontmatter', lambda _: 100)
    return root


def approve(plan):
    return apply_safe.apply(measure, plan, [item['id'] for item in plan['items']], plan['token'])


@pytest.mark.parametrize('mode', ['backup-failed', 'backup-wrong', 'reconnected', 'new-link', 'foreign', 'other-project'])
def test_link_never_moves_under_changed_conditions(profile, monkeypatch, mode):
    link = profile / 'skills/two words'
    link.symlink_to('unmounted')
    plan = apply_safe.link_plan(measure, link.name)
    if mode == 'backup-failed':
        monkeypatch.setattr(measure, '_backup_settings_file', lambda path: None)
    elif mode == 'backup-wrong':
        def wrong(path):
            (path / 'bad').write_text('{}')
            return path / 'bad'
        monkeypatch.setattr(measure, '_backup_settings_file', wrong)
    elif mode == 'reconnected':
        (link.parent / 'unmounted').mkdir()
    elif mode == 'new-link':
        link.rename(link.parent / 'original')
        link.symlink_to('different')
    elif mode == 'foreign':
        monkeypatch.setattr(measure, 'detect_runtime', lambda: 'codex')
    else:
        monkeypatch.chdir(profile)
    assert not approve(plan)['ok']
    assert link.is_symlink()


def test_only_selected_link_moves_and_occupied_restore_retries(profile):
    link = profile / 'skills/two words'
    other = profile / 'skills/two'
    link.symlink_to('missing folder')
    other.symlink_to('other')
    advice = targets.link_advice(measure)
    assert str(profile) in advice[0] and 'rm ' not in advice[0]
    applied = approve(apply_safe.link_plan(measure, link.name))
    assert applied['ok'], applied
    rid = applied['receipt']['receipt_id']
    archived = Path(applied['receipt']['items'][0]['archive'])
    assert os.readlink(archived) == 'missing folder' and not link.is_symlink()
    link.symlink_to('occupied')
    assert not apply_safe.undo(measure, rid)['ok']
    assert os.readlink(link) == 'occupied'
    link.rename(link.parent / 'saved')
    assert apply_safe.undo(measure, rid)['ok']
    assert os.readlink(link) == 'missing folder' and os.readlink(other) == 'other'
    assert not apply_safe.undo(measure, rid)['ok']


def test_interrupted_archive_and_pending_undo_serialized(profile, monkeypatch):
    link = profile / 'skills/dead'
    link.symlink_to('missing')
    append = apply_safe._append_receipt
    def interrupt(facade, row):
        if row.get('status') == 'item':
            assert not apply_safe.undo(facade, row['receipt_id'])['ok']
            raise KeyboardInterrupt
        append(facade, row)
    monkeypatch.setattr(apply_safe, '_append_receipt', interrupt)
    with pytest.raises(KeyboardInterrupt):
        approve(apply_safe.link_plan(measure, link.name))
    rid = apply_safe._receipts(measure)[0]['receipt_id']
    assert not link.is_symlink()
    assert apply_safe.undo(measure, rid)['ok'] and link.is_symlink()


@pytest.mark.parametrize('name', ['token-optimizer', 'token-coach', 'token-dashboard',
                                  'fleet-auditor', 'resume-checkpoint', 'alias', 'required', 'linked'])
def test_protect_owned_linked_and_required_skills(profile, name):
    skill = profile / 'skills' / name
    if name == 'linked':
        skill.symlink_to(profile)
    else:
        skill.mkdir()
        metadata = 'token-optimizer' if name == 'alias' else name
        (skill / 'SKILL.md').write_text('---\nname: ' + metadata + '\n---')
    (profile / 'CLAUDE.md').write_text('Run /required and mcp__lab__status')
    scope, data = targets.snapshot(measure)
    docs = targets.dependencies(measure, data)
    assert targets.skill_target(measure, name, scope, data, docs) is None
    assert targets.server_target(measure, 'lab', scope, data, docs, measure.count_mcp_tools_and_servers()) is None


def test_duplicate_requires_full_content_and_peer_identity(profile, monkeypatch):
    local = profile / 'skills/task'
    plugin = profile / 'plugins/pkg'
    peer = plugin / 'skills/task'
    for path in local, peer:
        path.mkdir(parents=True)
        (path / 'SKILL.md').write_text('one')
    (profile / 'plugins/installed_plugins.json').write_text(json.dumps({
        'plugins': {'pkg': [{'installPath': str(plugin)}]}}))
    scope, data = targets.snapshot(measure)
    def preview():
        return targets.skill_target(measure, 'task', scope, data, {}, duplicate=True)
    target = preview()
    assert target
    (peer / 'SKILL.md').write_text('two')
    assert preview() is None
    (peer / 'SKILL.md').write_text('one')
    (local / '.extra').write_text('secret')
    assert preview() is None
    row = dict(kind='duplicate_skill', id='duplicate_skill:task', target_scope=target)
    rid = 'd' * 32
    row['archive'] = str(targets.archive_path(measure, 'task', rid))
    assert not targets.move_skill(measure, row, rid)
    assert (local / 'SKILL.md').read_text() == 'one'


def test_same_named_project_mcp_is_never_local_evidence(profile):
    Path('.mcp.json').write_text('{"mcpServers":{"lab":{"command":"other"}}}')
    scope, data = targets.snapshot(measure)
    inventory = measure.count_mcp_tools_and_servers()
    assert 'lab' in inventory['ambiguous_servers']
    assert targets.server_target(measure, 'lab', scope, data, {}, inventory) is None


def mcp_plan():
    scope, data = targets.snapshot(measure)
    inventory = measure.count_mcp_tools_and_servers()
    target = targets.server_target(measure, 'lab', scope, data, {}, inventory)
    items = [dict(kind='unused_mcp', id='unused_mcp:lab', target_scope=target, tokens_per_request=120)]
    return dict(items=items, token=apply_safe.plan_token(items))


def test_changed_command_before_and_during_approval(profile, monkeypatch):
    plan = mcp_plan()
    monkeypatch.setattr(apply_safe, 'build_plan', lambda _: mcp_plan())
    changed = '{"mcpServers":{"lab":{"command":"different"}}}'
    measure.SETTINGS_PATH.write_text(changed)
    assert not approve(plan)['ok']
    assert measure.SETTINGS_PATH.read_text() == changed
    plan = mcp_plan()
    append = apply_safe._append_receipt
    def swap(facade, row):
        append(facade, row)
        if row.get('status') == 'intent':
            measure.SETTINGS_PATH.write_text(changed.replace('different', 'later'))
    monkeypatch.setattr(apply_safe, '_append_receipt', swap)
    assert not approve(plan)['ok']
    assert measure.SETTINGS_PATH.read_text() == changed.replace('different', 'later')


def test_restore_collision_never_overwrites_and_retry_preserves_edit(profile, monkeypatch):
    monkeypatch.setattr(apply_safe, 'build_plan', lambda _: mcp_plan())
    applied = approve(mcp_plan())
    assert applied['ok'], applied
    rid = applied['receipt']['receipt_id']
    data = json.loads(measure.SETTINGS_PATH.read_text())
    data['mcpServers']['lab'] = {'command': 'other'}
    data['other'] = True
    measure.SETTINGS_PATH.write_text(json.dumps(data))
    assert not apply_safe.undo(measure, rid)['ok']
    assert json.loads(measure.SETTINGS_PATH.read_text()) == data
    del data['mcpServers']['lab']
    measure.SETTINGS_PATH.write_text(json.dumps(data))
    assert apply_safe.undo(measure, rid)['ok']
    assert json.loads(measure.SETTINGS_PATH.read_text()) == {'mcpServers': {'lab': {'command': 'worker'}}, 'other': True}


@pytest.mark.parametrize('command', ['apply-safe', 'next', 'health'])
def test_codex_plugin_only_shell_detection(tmp_path, command):
    doc = (SCRIPTS.parents[2] / 'commands' / (command + '.md')).read_text()
    block = doc.split('```bash\n', 1)[1].split('\nfi\n', 1)[0]
    env = {'HOME': str(tmp_path), 'CLAUDE_PLUGIN_ROOT': str(tmp_path / '.codex/plugins/pkg')}
    got = subprocess.run(['bash', '-c', block + '\nfi\nprintf %s "$RUNTIME"'], env=env, capture_output=True, check=True)
    assert got.stdout == b'codex'


@pytest.mark.parametrize('change', ['pid-reuse', 'busy', 'added', 'same'])
def test_kill_stale_requires_exact_approved_session(profile, monkeypatch, capsys, change):
    from _measure import session_activity
    rows = [dict(pid=8765432, started='yesterday', elapsed_seconds=200000, elapsed_human='55h',
                 identity='terminal_cli', command='claude', activity={'status': 'idle'})]
    signals = []
    monkeypatch.setattr(measure, '_collect_health_data', lambda: {'running_sessions': rows})
    monkeypatch.setattr(measure, '_revalidate_terminal_cli', lambda *a, **k: True)
    monkeypatch.setattr(measure, '_posix_ancestor_pids', lambda pid: set())
    monkeypatch.setattr(measure, '_windows_ancestor_pids', lambda pid: set())
    monkeypatch.setattr(measure.os, 'kill', lambda pid, sig: signals.append(pid))
    monkeypatch.setattr(session_activity, 'activity', lambda *a, **k: {'source': 'none', 'reason': 'missing'})
    assert session_cleanup.run(measure, ['kill-stale']) != 0
    assert session_cleanup.run(measure, ['kill-stale', '--dry-run']) == 0
    token = capsys.readouterr().out.split('--confirm ')[-1].strip()
    if change == 'pid-reuse':
        rows[0]['started'] = 'today'
    elif change == 'busy':
        rows[0]['activity']['status'] = 'busy'
    elif change == 'added':
        rows.append(dict(rows[0], pid=8765433))
    result = session_cleanup.run(measure, ['kill-stale', '--confirm', token])
    assert (result == 0) == (change == 'same')
    assert signals == ([8765432] if change == 'same' else [])


def test_empty_destination_created_during_restore_survives(profile):
    src = profile / 'source'
    dst = profile / 'dest'
    src.mkdir()
    dst.mkdir()
    (src / 'SKILL.md').write_text('unchanged')
    with pytest.raises(OSError):
        targets._move_exclusive(src, dst)
    assert not list(dst.iterdir())
    assert (src / 'SKILL.md').read_text() == 'unchanged'


def test_exact_duplicate_round_trip_and_refuse_modified_backup(profile, monkeypatch):
    local = profile / 'skills/sample'
    plugin = profile / 'plugins/pkg'
    peer = plugin / 'skills/sample'
    for path in local, peer:
        path.mkdir(parents=True)
        (path / 'SKILL.md').write_text('---\nname: sample\n---\noriginal')
    (profile / 'plugins/installed_plugins.json').write_text(json.dumps({
        'plugins': {'pkg': [{'installPath': str(plugin)}]}}))
    scope, data = targets.snapshot(measure)
    docs = targets.dependencies(measure, data)
    target = targets.skill_target(measure, 'sample', scope, data, docs, duplicate=True)
    assert target
    items = [dict(kind='duplicate_skill', id='duplicate_skill:sample', target_scope=target, tokens_per_request=100)]
    plan = dict(items=items, token=apply_safe.plan_token(items))
    monkeypatch.setattr(apply_safe, 'build_plan', lambda _: plan)
    result = approve(plan)
    assert result['ok'], result
    receipt = result['receipt']
    archived = Path(receipt['items'][0]['archive']) / 'SKILL.md'
    archived.write_text('different')
    assert not apply_safe.undo(measure, receipt['receipt_id'])['ok']
    assert not local.exists()
    archived.write_bytes((peer / 'SKILL.md').read_bytes())
    assert apply_safe.undo(measure, receipt['receipt_id'])['ok']
    assert (local / 'SKILL.md').read_bytes() == (peer / 'SKILL.md').read_bytes()


def test_whitespace_edit_after_intent_invalidates_settings_digest(profile, monkeypatch):
    plan = mcp_plan()
    monkeypatch.setattr(apply_safe, 'build_plan', lambda _: plan)
    append = apply_safe._append_receipt
    raw = measure.SETTINGS_PATH.read_bytes() + b' '
    def swap(facade, row):
        append(facade, row)
        if row.get('status') == 'intent':
            measure.SETTINGS_PATH.write_bytes(raw)
    monkeypatch.setattr(apply_safe, '_append_receipt', swap)
    assert not approve(plan)['ok']
    assert measure.SETTINGS_PATH.read_bytes() == raw


def test_preview_keeps_paths_and_omits_config_and_hashes(profile):
    plan = mcp_plan()
    shown = apply_safe._display(plan)
    assert shown['context']['profile'] == str(profile.resolve())
    assert shown['items'][0]['path'] == str(measure.SETTINGS_PATH.resolve())
    assert 'worker' not in json.dumps(shown)
    assert 'sha256' not in json.dumps(shown)
    assert shown['token'] == plan['token']


def test_project_transcript_to_cli_receipt_and_back(profile, monkeypatch, capsys):
    """Use real project discovery, schema extraction, eligibility, writes and readback."""
    from _measure import cold_guard, keepwarm_auto
    from token_estimate import estimate_tokens
    today = datetime.now().date().isoformat()
    stamp = datetime.now(timezone.utc).isoformat()
    db = profile / 'activity.db'
    with sqlite3.connect(db) as conn:
        conn.execute('CREATE TABLE session_log (parent_daily_usage_json TEXT, daily_calls_json TEXT, '
                     'last_activity_day TEXT, date TEXT, daily_metrics_json TEXT)')
        conn.execute('CREATE TABLE skill_daily (date TEXT, skill TEXT, invocations INTEGER)')
        conn.execute('INSERT INTO session_log VALUES (?, ?, ?, ?, ?)', (
            json.dumps({today: {'model': {'requests': 10}}}), json.dumps({today: 10}), today, today,
            json.dumps({today: {'tool_calls': {}}})))
    conn.close()
    project = profile / 'projects' / measure._encode_project_dir_name(str(Path.cwd()))
    project.mkdir(parents=True)
    tool = dict(name='mcp__lab__query', input_schema={'type': 'object'}, description='table fields ' * 160)
    transcript = project / 'session.jsonl'
    transcript.write_text(json.dumps(dict(timestamp=stamp, cwd=str(Path.cwd()), tools=[tool])) + '\n')
    old = time.time() - 40 * 86400
    os.utime(measure.SETTINGS_PATH, (old, old))
    original = measure.SETTINGS_PATH.read_bytes()
    monkeypatch.setattr(measure, '_open_trends_db_readonly', lambda **kw: sqlite3.connect(db))
    monkeypatch.setattr(measure, '_use_codex_session_adapter', lambda: False)
    monkeypatch.setattr(measure, '_parse_session_jsonl', lambda p: {'daily_metrics': {today: {'skills': {}, 'tool_calls': {}}}})
    monkeypatch.setattr(measure, 'measure_components', lambda: {'mcp_tools': measure.count_mcp_tools_and_servers()})
    monkeypatch.setattr(measure, '_collect_management_data', lambda **kw: {
        'mcp_servers': {'active': [{'name': 'lab', 'source': 'local'}]}})
    monkeypatch.setattr(apply_safe.limit_units, 'limit_units', lambda *a, **kw: {'priced': True, 'units': 1})
    monkeypatch.setattr(apply_safe.autocompact_advice, 'recommend', lambda f: None)
    for module in cold_guard, keepwarm_auto:
        monkeypatch.setattr(module, 'plan_item', lambda f: None)
    assert apply_safe.main(measure, ['--json']) == 0
    preview = capsys.readouterr().out
    plan = json.loads(preview)
    assert [i['id'] for i in plan['items']] == ['unused_mcp:lab']
    tokens = estimate_tokens(json.dumps(tool, separators=(',', ':')))
    assert plan['items'][0]['tokens_per_request'] == tokens
    assert plan['items'][0]['net_usd_month'] is None
    assert apply_safe.main(measure, ['--yes', '--token', plan['token']]) == 0
    applied = capsys.readouterr().out
    rid = json.loads(applied)['receipt']['receipt_id']
    assert json.loads(measure.SETTINGS_PATH.read_bytes())['_disabledMcpServers']['lab'] == {'command': 'worker'}
    assert apply_safe.main(measure, ['--undo', rid]) == 0
    restored = capsys.readouterr().out
    assert json.loads(restored)['ok'] and measure.SETTINGS_PATH.read_bytes() == original
    assert 'worker' not in preview + applied + restored
    assert sum(estimate_tokens(text) for text in (preview, applied, restored)) < tokens
    os.utime(measure.SETTINGS_PATH, (old, old))
    Path('.mcp.json').write_text('{"mcpServers":{"lab":{"command":"project"}}}')
    assert apply_safe.build_plan(measure)['items'] == []
