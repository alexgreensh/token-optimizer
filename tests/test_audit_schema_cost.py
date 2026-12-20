"""Tool schema, deferred menu and lookup observations stay in their project."""
import json
import sys
import zlib
from types import SimpleNamespace
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'skills/token-optimizer/scripts'))
from _measure import connector_cache, prefix_cost, schema_cost, transcript_product
from token_estimate import estimate_tokens

NOW = datetime(2026, 12, 20, tzinfo=timezone.utc)
NAME = 'mcp__lab__read'
SCHEMA = dict(name=NAME, input_schema={'type': 'object'}, description='private payload' * 80)
MENU = dict(attachment=dict(type='deferred_tools_delta', addedLines=[NAME]))
CALL = dict(type='tool_use', name='ToolSearch', id='private-id', input={'query': 'private query'})
RESULT = dict(type='tool_result', tool_use_id='private-id',
              content=[dict(type='tool_reference', tool_name=NAME)])


def encode(value):
    return json.dumps(value, separators=(',', ':'), ensure_ascii=False)


def history(path, *rows, day=18, local=True):
    stamp = f'2026-12-{day}T00:00:00Z'
    if local:
        rows = (dict(cwd=str(Path.cwd())), *rows)
    path.write_text(''.join(encode(dict(timestamp=stamp, **row)) + '\n' for row in rows))
    return path


def lookup(result):
    return [dict(type='assistant', message=dict(content=[CALL])),
            dict(type='user', message=dict(content=[result]))]


def scan(project, *paths):
    return transcript_product.scan(paths, now=NOW, project=project.resolve())


@pytest.mark.parametrize('extra', [[], [dict(cwd='/other/a_b')],
                                   [dict(cwd=str(Path.cwd())), dict(cwd='/other/a_b')]])
def test_cleanup_requires_unambiguous_cwd_even_on_untagged_lines(tmp_path, extra):
    rows = [dict(type='user', message={'content': 'hello'}, **row) for row in extra]
    path = history(tmp_path / 'collision.jsonl', *rows, dict(tools=[SCHEMA]), local=False)
    assert not scan(tmp_path, path)['project_connectors']


def test_new_schema_never_erases_earlier_lookup(tmp_path):
    older = history(tmp_path / 'older.jsonl', dict(cwd=str(Path.cwd())), MENU, *lookup(RESULT))
    newer = history(tmp_path / 'newer.jsonl', dict(cwd=str(Path.cwd()), tools=[SCHEMA]), day=19)
    assert scan(tmp_path, newer)['project_connectors']
    assert not scan(tmp_path, older)['project_connectors']
    assert not scan(tmp_path, older, newer)['project_connectors']
    assert not scan(tmp_path, newer, older)['project_connectors']


def test_actual_definition_replaces_guesses_in_audit_and_prefix_cost(tmp_path):
    path = history(tmp_path / 'a.jsonl', dict(request={'tools': [SCHEMA]}))
    check = scan(tmp_path, path)
    row = check['schema_costs']['lab']
    assert row['prefix_bytes'] == len(encode(SCHEMA).encode())
    assert row['prefix_tokens'] == estimate_tokens(encode(SCHEMA))
    inventory = dict(server_names=['lab', 'missing'], tokens=150, server_count=2)
    updated = schema_cost.observed_components(dict(mcp_tools=inventory), check)['mcp_tools']
    assert updated['tokens'] == row['prefix_tokens'] and updated['unknown_servers'] == 1
    assert row['net_context_tokens'] is None and row['cache_cost'] is None
    comp = dict(kind='mcp_server', tokens=400, tool_count=1, schema_cost=row)
    assert prefix_cost._component_tokens(comp, True) == updated['tokens']
    assert prefix_cost._component_tokens(comp, False) == updated['tokens']


def test_menu_plus_lookup_and_loaded_schema_count_once(tmp_path):
    path = history(tmp_path / 'd.jsonl', MENU, *lookup(RESULT), dict(tools=[SCHEMA]), dict(tools=[SCHEMA]))
    result = scan(tmp_path, path)
    row = result['schema_costs']['lab']
    assert row['prefix_tokens'] == estimate_tokens(NAME)
    assert row['lookup_calls'] == 1
    assert row['lookup_tokens'] == sum(estimate_tokens(encode(o)) for o in (CALL, RESULT))
    assert row['loaded_tokens'] == estimate_tokens(encode(SCHEMA))
    assert row['net_context_tokens'] == 0 and result['project_connectors'] == []
    blob = connector_cache._pack(transcript_product._read_events(path))
    for private in (b'private payload', b'private query', b'private-id'):
        assert private not in zlib.decompress(blob)
    assert connector_cache._unpack(blob)['surface'] == transcript_product._read_events(path)['surface']


def test_project_and_usage_boundaries(tmp_path):
    other = tmp_path / 'other'
    other.mkdir()
    first = history(tmp_path / 'a.jsonl', MENU, dict(attachment=dict(
        type='skill_listing', isInitial=True, content='- task: Example\n- next: Another')))
    second = history(other / 'b.jsonl', dict(tools=[SCHEMA]), day=19)
    collision = history(tmp_path / 'c.jsonl', dict(cwd='/different/project', tools=[SCHEMA]), day=19)
    result = scan(tmp_path, first, second, collision)
    assert result['listed_skills'] == ['next', 'task']
    assert result['schema_costs']['lab']['loading'] == 'deferred'
    assert result['project_connectors'][0]['server'] == 'lab'
    assert not scan(tmp_path, second, collision)['project_connectors']


@pytest.mark.parametrize('reply', [None, RESULT, dict(RESULT, is_error=True), dict(RESULT, content=[])])
def test_missing_schema_or_lookup_is_unknown(tmp_path, reply):
    records = lookup(reply) if reply else lookup(RESULT)[:1]
    result = scan(tmp_path, history(tmp_path / 'd.jsonl', MENU, *records))
    assert result['project_connectors'] == []
    assert result['schema_costs']['lab']['incomplete']
    assert result['unmatched_lookups']['calls'] == int(reply != RESULT)


def test_compare_same_tools_after_all_lookup_costs(tmp_path):
    eager = history(tmp_path / 'e.jsonl', dict(tools=[SCHEMA]), day=19)
    deferred = history(tmp_path / 'd.jsonl', MENU, *lookup(dict(RESULT, content=[SCHEMA])))
    report = scan(tmp_path, eager, deferred)
    row = report['schema_costs']['lab']
    cost = estimate_tokens(NAME) + estimate_tokens(encode(CALL)) + estimate_tokens(encode(dict(RESULT, content=[SCHEMA])))
    assert row['net_context_tokens'] == estimate_tokens(encode(SCHEMA)) - cost < 0
    assert not schema_cost.applicable(dict(server_names=['lab'], ambiguous_servers=['lab']), report)
    with_menu_only = scan(tmp_path, eager, history(tmp_path / 'menu.jsonl', MENU))
    assert with_menu_only['schema_costs']['lab']['net_context_tokens'] == estimate_tokens(encode(SCHEMA)) - estimate_tokens(NAME)


def test_tool_counts_are_not_schema_measurements():
    assert prefix_cost._component_tokens(dict(kind='mcp_server', tool_count=20, tokens=12000), True) == 0


def test_recommend_only_positive_observed_pair_without_gateway_or_override(tmp_path, monkeypatch):
    for key in ('ANTHROPIC_BASE_URL', 'ENABLE_TOOL_SEARCH', 'CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS',
                'CLAUDE_CODE_DISABLE_MCP_DEFERRED'):
        monkeypatch.delenv(key, raising=False)
    eager = history(tmp_path / 'a.jsonl', dict(tools=[SCHEMA]), day=19)
    deferred = history(tmp_path / 'd.jsonl', MENU)
    report = scan(tmp_path, eager, deferred)
    config = {'mcpServers': {'lab': {}}}
    facade = SimpleNamespace(SETTINGS_PATH=tmp_path / 'settings.json',
                             _read_settings_json_checked=lambda: (config, None, True))
    inventory = dict(server_names=['lab'], server_sources={'lab': str(facade.SETTINGS_PATH) + ':mcpServers'})
    assert 'Test Tool Search for lab' in schema_cost.advice(inventory, report, facade)
    config['mcpServers']['lab']['alwaysLoad'] = True
    assert 'Test Tool Search' not in schema_cost.advice(inventory, report, facade)
    config['mcpServers']['lab'].clear()
    monkeypatch.setenv('ANTHROPIC_BASE_URL', 'https://gateway.invalid')
    assert 'Test Tool Search' not in schema_cost.advice(inventory, report, facade)
