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
