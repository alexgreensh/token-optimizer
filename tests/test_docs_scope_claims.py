"""N15-N18: published scope statements agree with the code and with each other."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
README = (ROOT / 'README.md').read_text(encoding='utf-8')
METHOD = (ROOT / 'docs/METHODOLOGY.md').read_text(encoding='utf-8')
DETECTORS = ROOT / 'skills/token-optimizer/scripts/detectors'


def test_n15_leak_check_matches_r7():
    leak = METHOD.split('**Leak check.**')[1].split('5. **')[0]
    assert 'transcript-proven' in leak and 'synthetic' in leak
    assert 'or benchmark sessions in' not in leak


def test_n16_network_and_hook_promises_are_scoped():
    assert 'Zero network calls' not in README
    assert 'All hooks are non-blocking' not in README
    assert 'keep-warm' in README.split('Does it send any data anywhere?')[1].split('</details>')[0].lower()
    hurt = README.split('Can it hurt my session?')[1].split('</details>')[0]
    assert 'repeat read' in hurt and 'TOKEN_OPTIMIZER_READ_CACHE_MODE=shadow' in hurt


def test_n17_quality_score_is_a_pressure_indicator():
    q = README.split('## Quality Scoring')[1].split('![')[0]
    assert 'resource-pressure indicator' in q
    assert 'measurably dumber' not in q and 'exactly when' not in q
    assert 'separate' in q and 'MRCR' in q


def _registry_names():
    src = (DETECTORS / 'registry.py').read_text(encoding='utf-8')
    return re.findall(r'\{"name": "(\w+)"', src)


def test_n18_table_and_count_come_from_registry_plus_separate_checks():
    names = _registry_names()
    modules = sorted(p.stem for p in DETECTORS.glob('*.py') if p.stem not in ('registry', '__init__'))
    reg_src = (DETECTORS / 'registry.py').read_text(encoding='utf-8')
    separate = [m for m in modules if 'detectors.' + m + ' ' not in reg_src]
    assert sorted(separate) == ['pdf_ingestion', 'websearch_routing']
    sec = README.split('### Waste detectors')[1].split('### ')[0]
    rows = [l for l in sec.splitlines() if l.startswith('| ') and not l.startswith('| Detector') and not l.startswith('|---')]
    total = len(names) + len(separate)
    assert len(rows) == total
    assert '%d detectors' % total in sec and '%d in the session registry' % len(names) in sec
    assert any('Bash' in r for r in rows)


def test_the_product_prints_no_network_or_daily_stop_claim_that_is_false():
    import re
    from pathlib import Path
    measure = Path(__file__).resolve().parents[1] / 'skills/token-optimizer/scripts/_measure'
    text = {n: (measure / n).read_text(encoding='utf-8') for n in ('lifecycle.py', 'keepwarm_auto.py', 'keepwarm_budget.py')}
    assert not re.search('zero network calls|no data is transmitted externally', text['lifecycle.py'], re.I)
    for name, count in (('keepwarm_auto.py', 1), ('keepwarm_budget.py', 2)):
        assert 'stop for the day' not in text[name]
        assert text[name].count('after which automatic pings pause for 24 hours') == count
