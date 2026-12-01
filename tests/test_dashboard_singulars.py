"""No tab of the dashboard puts a bare plural after a count. Invented data."""
import re

import pytest

import test_savings_story_render as tr

ASSETS = tr.ASSETS
NOUNS = ('tokens|sessions|days|hours|times|calls|lines|skills|servers|tools|pings|threads|warnings|compressions|'
         'compactions|events|actions|outputs|characters|commands|features')
# EXPR + ' plural': a count glued to a plural with no singular beside it.
GLUED = re.compile(r"(\w+|\)) \+\s+'(?:</?\w[^>']*>)?~? ?(?:(?:user|plugin|more|more recommended|main-thread|API|Opus) )?(?:" + NOUNS + r")\b")
BRACKET = re.compile(r"'[^'\n()]* \w+\(s\)(?=[ .,'])")


@pytest.mark.parametrize('name', sorted(p.name for p in ASSETS.glob('*.js')) + ['dashboard.html'])
def test_no_count_is_glued_to_a_plural(name):
    # Whole text, not line by line: a count may end one line and its noun open the next.
    text = (ASSETS / name).read_text(encoding='utf-8')
    found = []
    for m in list(GLUED.finditer(text)) + list(BRACKET.finditer(text)):
        before = text[max(0, m.start() - 400):m.end()].rsplit("'", 1)[0].rstrip(" +\n")
        # A name, not a count: "Claude Code sessions found", "the last 3 days' tokens".
        if re.search(r"(runtime_label \|\| '[^']*'\)|this runtime'\)|rwRoutingWindowTxt|roLabel)$", before):
            continue
        if "=== 1 ? '1 day tracked' : " in text[m.start() - 60:m.end()] and m.group(1) == 'trackedDays':
            continue  # its singular is the other branch
        found.append('%d: %s' % (text.count('\n', 0, m.start()) + 1, text[max(0, m.start() - 40):m.end() + 10]))
    assert not found, '\n'.join(found)


def test_health_tab_reads_in_the_singular():
    s = tr.full()
    s['hook_skips'] = {'overruns': 1, 'skipped_compressions': 1, 'skip_rate': 0.5}
    data = {'savings': s, 'trends': {'quality_trend': [{'avg_quality': 80, 'sessions': 1}]}}
    html = tr.call('healthNotesHtml(data)', data)
    assert 'your last 1 session.' in html
    assert 'ran out of time 1 time and skipped about 1 compression (' in html
    data['trends']['quality_trend'][0]['sessions'] = 1200
    s['hook_skips'].update(overruns=2, skipped_compressions=3)
    html = tr.call('healthNotesHtml(data)', data)
    assert 'your last 1,200 sessions.' in html
    assert 'ran out of time 2 times and skipped about 3 compressions (' in html


def test_codex_memory_row():
    src = tr.TEMPLATE.read_text(encoding='utf-8')
    body = re.search(r'function codexMemRuntimeValue\(.*\n', src).group(0)
    out = tr._node(body + "const r = (t, n, c) => codexMemRuntimeValue({available: true, thread_count: n, "
                   "total_memory_tokens: t, truncated: c}, String);"
                   "process.stdout.write([r(1, 1), r(9, 2), r(9, 1, true)].join('|'));", {})
    assert out.split('|') == ['1 token / 1 thread', '9 tokens / 2 threads', '9 tokens / 1+ threads (partial: scan cap reached)']


def test_every_dashboard_script_parses(tmp_path):
    src = tr.TEMPLATE.read_text(encoding='utf-8')
    scripts = [m for m in re.findall(r'<script(?![^>]*\bsrc=)([^>]*)>(.*?)</script>', src, re.S)
               if 'json' not in m[0]] + [('', p.read_text(encoding='utf-8')) for p in ASSETS.glob('*.js')]
    assert len(scripts) > 1
    for _attrs, body in scripts:
        # Placeholders the generator fills are not JavaScript yet.
        body = re.sub(r'(?m)^\s*/\*__[A-Z_]+__\*/\s*$', '', body)
        # By file: Linux caps one argument at 128 KB, Windows the whole line at 32 KB.
        (tmp_path / 's.js').write_text(body, encoding='utf-8')
        tr._node("new Function(require('fs').readFileSync(JSON.parse(process.argv[2]).p, 'utf8')); "
                 "process.stdout.write('ok');", {'p': str(tmp_path / 's.js')})
