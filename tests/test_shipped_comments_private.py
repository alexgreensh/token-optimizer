"""Shipped comments and docstrings quote no individual's recorded figures."""
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PRIVATE = re.compile(r"(?i)\b(real|live) ledger\b|\bauthor's own\b|\ba heavy \w+ user measured\b"
                     r"|\ba user's sessions holding \d|\bon (a measured|one) real project\b"
                     r"|\btypical 30d sample\b|\bmeasured on Hermes: cumulative")
SOURCE = ("skills/token-optimizer/scripts", "plugins/token-optimizer/skills/token-optimizer/scripts",
          "cowork/token-optimizer/skills/token-optimizer/scripts", "hermes", "hooks")


@pytest.mark.parametrize("folder", SOURCE)
def test_shipped_comments_quote_no_individuals_figures(folder):
    found = []
    for path in sorted((ROOT / folder).rglob("*.py")):
        flat = re.sub(r"\s*\n\s*#?\s*", " ", path.read_text(encoding="utf-8"))
        for match in PRIVATE.finditer(flat):
            if re.search(r"\d", flat[match.start():match.end() + 80]):
                found.append((path.name, match.group(0)))
    assert found == []
