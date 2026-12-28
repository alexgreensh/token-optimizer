"""A detector's savings claim follows the model's own price card, never a number written in the code."""
import ast
import re
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "token-optimizer" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import price_ratios  # noqa: E402
from detectors import overpowered  # noqa: E402


def _finding(monkeypatch, usage):
    monkeypatch.setattr(overpowered, "detect_runtime", lambda: "claude")
    found = overpowered.detect_overpowered({"model_usage": usage, "total_output_tokens": 2_000,
                                            "api_calls": 10, "tool_calls": {"Read": 20}})
    return found[0] if found else None


@pytest.mark.parametrize("model, share", [
    ("claude-opus-5-6", 0.50), ("claude-opus-5", 0.60), ("claude-fable-5-2", 0.75), ("claude-fable-5", 0.80)])
def test_each_model_is_compared_at_its_own_card(monkeypatch, model, share):
    found = _finding(monkeypatch, {model: 1_000_000})
    assert found["savings_tokens"] == pytest.approx(share * 1_000_000, abs=1)
    assert f"~{share:.0%} cost reduction" in found["suggestion"]


def test_two_models_each_count_at_their_own_price(monkeypatch):
    found = _finding(monkeypatch, {"claude-opus-5-6": 600_000, "claude-fable-5": 400_000, "claude-haiku-5-5": 10})
    assert found["savings_tokens"] == pytest.approx(600_000 * 0.50 + 400_000 * 0.80, abs=1)
    assert "claude-opus-5-6" in found["evidence"]


def test_a_new_price_changes_the_claim(monkeypatch):
    cards = {"sonnet": {"input": 1.0}, "claude-opus-5-6": {"input": 8.0}}
    monkeypatch.setattr(price_ratios, "card", lambda model, context_tokens=0: cards.get(model))
    assert _finding(monkeypatch, {"claude-opus-5-6": 800_000})["savings_tokens"] == 700_000


def test_without_a_readable_price_nothing_is_claimed(monkeypatch):
    monkeypatch.setattr(price_ratios, "card", lambda model, context_tokens=0: None)
    assert _finding(monkeypatch, {"claude-opus-5-6": 800_000}) is None


def _fixed_claims(source):
    """Percentages of cost in text, and constants named like a price."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and re.search(
                r"\d+(\.\d+)?\s*%\s*(cost|cheaper|less|off|of the (input )?price)|\$\s?[\d.]+\s*(/|per )", node.value):
            found.append((node.lineno, node.value[:60]))
        elif isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and re.search(r"RATE|PRICE|COST|USD", t.id) for t in node.targets):
            found.append((node.lineno, ast.unparse(node.targets[0])))
    return found


def test_the_scan_sees_both_old_forms():
    assert _fixed_claims('_INPUT_RATE = {"opus": 5.0}') and _fixed_claims('x = "hits (90% cost reduction)"')
    assert _fixed_claims('x = "$5 per million"') and not _fixed_claims('x = "under $0.01"')  # a rounding text


@pytest.mark.parametrize("path", sorted((SCRIPTS / "detectors").glob("*.py")), ids=lambda p: p.name)
def test_no_detector_carries_a_fixed_price(path):
    assert _fixed_claims(path.read_text(encoding="utf-8")) == []
