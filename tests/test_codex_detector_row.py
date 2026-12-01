"""docs/codex.md names the detectors that can report on a Codex log, and no others."""
import json
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'skills/token-optimizer/scripts'))
import codex_session  # noqa: E402
from detectors import registry, websearch_routing  # noqa: E402

LABEL = {'output_waste': 'output waste', 'websearch_routing': 'web search overhead'}
# The same events told twice: failing retries (churn and cascade), one repeated request with 900 words
# and many verbs (looping and decomposition), and six turns with thinking 10 times the output.
PROMPT = 'add create update fix remove delete the parser ' + 'word ' * 900
SAME = 'explanation ' * 2500
TURNS = 6


def claude_log():
    for _ in range(TURNS):
        yield {'type': 'user', 'message': {'content': PROMPT}}
        yield {'type': 'assistant', 'message': {
            'usage': {'output_tokens': 3000, 'thinking_tokens': 30000},
            'content': [{'type': 'tool_use', 'name': 'Read', 'input': {'path': 'a'}}]}}
        yield {'type': 'tool_result', 'is_error': True, 'content': 'error: failed'}


def codex_log(tool='Read'):
    usage = {'input_tokens': 100, 'cached_input_tokens': 0, 'output_tokens': 3000, 'reasoning_output_tokens': 30000}
    for n in range(TURNS):
        yield {'type': 'event_msg', 'payload': {'type': 'user_message', 'message': PROMPT}}
        yield {'type': 'response_item', 'payload': {'type': 'function_call', 'name': tool, 'arguments': '{"path": "a"}',
                                                    'call_id': str(n)}}
        yield {'type': 'response_item', 'payload': {'type': 'function_call_output', 'call_id': str(n),
                                                    'output': 'error: failed'}}
        yield {'type': 'event_msg', 'payload': {'type': 'agent_message', 'message': SAME}}
        total = {k: v * (n + 1) for k, v in usage.items()}
        yield {'type': 'event_msg', 'payload': {'type': 'token_count', 'info': {
            'last_token_usage': usage, 'total_token_usage': total}}}


def write(path, records):
    path.write_text(''.join(json.dumps(r) + '\n' for r in records), encoding='utf-8')
    return str(path)


def reporting(data):
    return {f['name'] for f in registry.run_all_detectors(data)}


def codex_reporting(path, monkeypatch):
    monkeypatch.setenv('TOKEN_OPTIMIZER_RUNTIME', 'codex')
    data = dict(codex_session.parse_session_jsonl(path), jsonl_path=path,
                turns=codex_session.parse_session_turns(path))
    found = reporting(data)
    calls = dict(codex_session.parse_session_jsonl(path)['tool_calls'])
    if websearch_routing.detect_websearch_routing({'tool_calls': {k: v * 5 for k, v in calls.items()},
                                                   'session_count': 5, 'days': 30}):
        found.add('websearch_routing')
    return found


def test_the_same_patterns_do_report_in_a_claude_log(tmp_path, monkeypatch):
    # The control: without it, "reports nothing on Codex" could only mean a weak pattern.
    monkeypatch.setenv('TOKEN_OPTIMIZER_RUNTIME', 'claude')
    path = write(tmp_path / 'c.jsonl', claude_log())
    assert {'retry_churn', 'tool_cascade', 'looping', 'bad_decomposition', 'wasteful_thinking'} <= reporting(
        {'jsonl_path': path, 'turns': []})


@pytest.mark.parametrize('tool,web', [('WebSearch', True), ('WebFetch', True), ('mcp__tavily__tavily_crawl', True),
                                      ('web_search', False)])
def test_only_named_web_tools_count_on_codex(tmp_path, monkeypatch, tool, web):
    path = write(tmp_path / 'x.jsonl', codex_log(tool))
    assert ('websearch_routing' in codex_reporting(path, monkeypatch)) is web


def test_the_docs_row_matches_the_detectors(tmp_path, monkeypatch):
    found = codex_reporting(write(tmp_path / 'a.jsonl', codex_log()), monkeypatch)
    found |= codex_reporting(write(tmp_path / 'b.jsonl', codex_log('WebSearch')), monkeypatch)
    rows = [line for line in (ROOT / 'docs/codex.md').read_text(encoding='utf-8').splitlines()
            if line.startswith('| Waste detectors |')]
    assert len(rows) == 1
    cells = [c.strip() for c in rows[0].strip('|').split('|')]
    # "What's different" has a Claude Code column before the Codex one.
    count, names = re.match(r'(\d+)(?: detectors)?: ([^(]+)', cells[2 if len(cells) > 2 else 1]).groups()
    named = {re.sub(r'^and ', '', n.strip()) for n in names.split(',')}
    assert named == {LABEL.get(n, n) for n in found} and int(count) == len(found)
