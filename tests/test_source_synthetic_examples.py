"""Shipped source explains its methods with synthetic examples only: no passage
presents figures as observed on a user's own ledger."""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TREES = ("skills", "plugins/token-optimizer/skills", "cowork/token-optimizer/skills")


def test_measure_sources_carry_no_ledger_observations():
    offenders = []
    for tree in TREES:
        for path in sorted((ROOT / tree / "token-optimizer/scripts/_measure").glob("*.py")):
            text = path.read_text(encoding="utf-8").lower()
            for phrase in ("this user's ledger", "on this ledger"):
                if phrase in text:
                    offenders.append(f"{path.relative_to(ROOT)}: {phrase}")
    assert not offenders, offenders
