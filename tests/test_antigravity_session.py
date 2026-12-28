"""U4 — Antigravity session normalizer."""
import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "token-optimizer" / "scripts"))

from antigravity_session import (  # noqa: E402
    model_id_for_display_name,
    normalize_session,
)

_SCRIPTS = str(Path(__file__).resolve().parents[1] / "skills" / "token-optimizer" / "scripts")


def _raw(**overrides):
    base = {
        "conversation_id": "abc-123",
        "surface": "antigravity-cli",
        "generations": [{"input_tokens": 1, "output_tokens": 1, "cache_read_tokens": 0,
                         "thinking_tokens": 0, "response_tokens": 1, "model_display_name": "Gemini 3.5 Flash (Medium)",
                         "estimated_tokens_used": 0, "max_context_tokens": 256000}],
        "input_tokens": 100,
        "output_tokens": 50,
        "cache_read_tokens": 20,
        "thinking_tokens": 30,
        "last_fill": 0.5,
        "last_max_context": 256000,
        "model_display_name": "Gemini 3.5 Flash (Medium)",
        "undecodable_rows": 0,
        "tool_call_count": 3,
        "user_input_count": 2,
        "start_time": 1000.0,
        "end_time": 1120.0,
        "title": None,
        "workspace": "/home/me/proj",
        "killed": False,
        "not_fully_idle": False,
        "nesting_depth": 0,
    }
    base.update(overrides)
    return base


def test_two_geminiple_generations_summed():
    s = normalize_session(_raw(input_tokens=100, output_tokens=50, cache_read_tokens=20, thinking_tokens=30, user_input_count=2))
    assert s is not None
    assert s["total_input_tokens"] == 120  # fresh + cache_read rollup
    assert s["total_output_tokens"] == 50
    assert s["total_cache_read"] == 20
    assert s["model_id"] == "gemini-3.5-flash"
    assert s["cost_source"] == "antigravity_list_price_estimate"
    assert s["dedup_key"] == "antigravity:antigravity-cli:abc-123"
    assert s["runtime"] == "antigravity"
    assert s["billing_provider"] == "google-antigravity"


def test_import_does_not_pull_measure():
    code = (
        "import sys; sys.path.insert(0, %r); "
        "import antigravity_session; "
        "print('measure' in sys.modules)" % _SCRIPTS
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "False"


def test_credits_cost_source():
    s = normalize_session(_raw(consumed_credits=12))
    assert s["credits"] == 12
    assert s["cost_source"] == "antigravity_credits"


def test_unknown_model_retained_no_cost():
    s = normalize_session(_raw(model_display_name="Some Future Model"))
    assert s is not None
    assert s["cost_usd"] == 0.0
    assert s["cost_source"] == "antigravity_no_cost_data"
    assert s["model"] == "Some Future Model"
    assert s["model_id"] is None


def test_model_context_window():
    s = normalize_session(_raw(last_max_context=256000))
    assert s["model_context_window"] == 256000
    s2 = normalize_session(_raw(last_max_context=None))
    assert s2["model_context_window"] == 256000  # default lookup


def test_killed_incomplete():
    s = normalize_session(_raw(killed=True))
    assert s["incomplete"] is True
    assert s["end_reason"] == "killed"


def test_empty_raw_is_none():
    assert normalize_session({}) is None
    assert normalize_session(None) is None
    assert normalize_session(_raw(generations=[], user_input_count=0, input_tokens=0, output_tokens=0)) is None


def test_quality_dict_carries_score_grade_band():
    s = normalize_session(_raw())
    assert s is not None
    assert "score" in s["quality"]
    assert "grade" in s["quality"]
    assert "band" in s["quality"]
    assert s["quality_score"] is None
    assert s["quality_grade"] == "?"
    assert s["quality_band"] is not None


def test_flash_lite_is_not_priced_as_flash():
    assert model_id_for_display_name("Gemini 2.5 Flash-Lite") == "gemini-2.5-flash-lite"
    assert model_id_for_display_name("Gemini 2.5 Flash Lite (Low)") == "gemini-2.5-flash-lite"
    assert model_id_for_display_name("Gemini 3.1 Flash Lite") == "gemini-3.1-flash-lite"
    assert model_id_for_display_name("gemini-2.5-flash-lite-001") == "gemini-2.5-flash-lite"


def test_unknown_gemini_variants_do_not_borrow_a_family_card():
    assert model_id_for_display_name("Gemini 3.5 Flash Tiny") is None
    assert model_id_for_display_name("Gemini 2.5 Flash Image") is None
    assert model_id_for_display_name("Gemini 3.5 Flash Live") is None
    assert model_id_for_display_name("Gemini 3.1 Pro Ultra") is None
    assert model_id_for_display_name("gemini-2.5-flash-20260101") == "gemini-2.5-flash"
    assert model_id_for_display_name("gemini-2.5-flash-001") == "gemini-2.5-flash"


def test_model_id_mapping():
    assert model_id_for_display_name("Gemini 3.5 Flash (Medium)") == "gemini-3.5-flash"
    assert model_id_for_display_name("Gemini 3.6 Flash") == "gemini-3.6-flash"
    assert model_id_for_display_name("Gemini 99.7 Flash (High)") is None
    assert model_id_for_display_name("Some Future Model") is None
    assert model_id_for_display_name("") is None
    assert model_id_for_display_name(None) is None


def test_model_breakdown_uses_each_generation_and_preserves_unknown():
    generations = [
        {'model_display_name': 'Gemini 3.5 Flash', 'input_tokens': 100, 'output_tokens': 20, 'cache_read_tokens': 10},
        {'model_display_name': 'Gemini 3.6 Flash', 'input_tokens': 200, 'output_tokens': 30, 'cache_read_tokens': 40},
        {'model_display_name': 'Future model', 'input_tokens': 300, 'output_tokens': 50, 'cache_read_tokens': 60},
    ]
    s = normalize_session(_raw(generations=generations, input_tokens=600, output_tokens=100, cache_read_tokens=110))
    assert s['model_usage_breakdown']['gemini-3.5-flash']['fresh_input'] == 100
    assert s['model_usage_breakdown']['gemini-3.6-flash']['cache_read'] == 40
    assert s['model_usage_breakdown']['Future model']['output'] == 50


def test_normalize_preserves_tool_breakdown_errors_response_and_gaps():
    s = normalize_session(
        _raw(
            response_tokens=20,
            tool_call_count=4,
            tool_calls_by_name={"read_file": 3, "run_command": 1, "total": 999},
            tool_error_count=1,
            step_gaps_seconds=[1.0, 2.0, 10.0, 20.0],
        )
    )
    assert s is not None
    assert s["response_tokens"] == 20
    assert s["tool_calls"] == {"read_file": 3, "run_command": 1}
    assert s["tool_error_count"] == 1
    assert s["step_gaps_seconds"] == [1.0, 2.0, 10.0, 20.0]
    assert s["avg_call_gap_seconds"] is None
    assert s["max_call_gap_seconds"] is None
    assert s["p95_call_gap_seconds"] is None


def test_tool_calls_never_carry_a_total_key():
    """PR #366 finding: _sum_tool_calls sums every key of tool_calls_json, so a
    'total' entry would be counted as a tool named 'total' (and double-count)."""
    s = normalize_session(_raw(tool_call_count=7))
    assert s is not None
    assert "total" not in s["tool_calls"]
    s = normalize_session(_raw(tool_calls_by_name={"total": 3}))
    assert s is not None
    assert s["tool_calls"] == {}


PRICES = json.loads((REPO / "skills" / "token-optimizer" / "pricing" / "prices.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("card", sorted(PRICES["gemini"]))
def test_every_priced_gemini_model_is_found_by_its_display_name(card):
    # Read from the price table, so a model added by the daily refresh is covered here too.
    shown = " ".join(part.capitalize() for part in card.split("-"))
    for name in (shown, *(f"{shown} ({effort})" for effort in ("Low", "Medium", "High", "XHigh")), card, card + "-high"):
        assert model_id_for_display_name(name) == card, name


def test_a_gemini_name_without_a_version_has_no_price():
    for name in ("Gemini Neon (High)", "Gemini Carbon", "Gemini 4", "Gemini"):
        assert model_id_for_display_name(name) is None


def test_older_names_that_left_the_table_are_still_found():
    assert model_id_for_display_name("Gemini 3.1 Pro (High)") == "gemini-3.1-pro"
    assert model_id_for_display_name("Gemini 3 Flash") == "gemini-3-flash"
