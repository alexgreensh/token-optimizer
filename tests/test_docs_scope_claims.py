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
