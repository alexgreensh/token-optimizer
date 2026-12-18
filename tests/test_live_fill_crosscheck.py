"""When the host's fill figure disagrees with ours, our window is wrong.

live-fill.json carries used_percentage supplied by Claude Code itself, already
gated on freshness and session match. When that gate passes, the host figure
wins -- which is correct, since the host knows the real window and we only infer
it.

The subtle part: that rescue makes a misconfiguration invisible. The user sees a
correct percentage, so nothing looks broken, while the inferred window stays
wrong for every other consumer (the dashboard, trends, the savings estimate).
Recording the disagreement is what turns a silent save into a signal.

This layer is a corroborator, not a primary source. When live-fill.json is
stale, missing, or from another session it says nothing, and the disclosure and
contradiction guards still stand on their own.

Run: python3 -m pytest tests/test_live_fill_crosscheck.py -v
"""
from helpers.measure_split import measure_source as _split_measure_source

import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "skills" / "token-optimizer" / "scripts"
sys.path.insert(0, str(SCRIPTS))


@pytest.fixture(scope="module")
def source_view():
    # Build the inspection view only on the shard that runs these tests.
    return _split_measure_source(SCRIPTS / "measure.py")


def test_host_value_is_still_preferred(source_view):
    """The host wins. This layer observes, it does not overrule."""
    # The host's used_percentage is the one figure that does not depend on our
    # inferred window: it is kept verbatim.
    assert "host_fill_pct = min(1.0, max(0.0, _used / 100.0))" in source_view
    # Inside the cross-check the host may overrule us, never the reverse: the
    # model-window fill may only be set FROM the host figure, and the effective
    # fill only derived from it (rescaled onto a user-shrunk compact window).
    block = source_view[source_view.index("if host_fill_pct is not None:"):][:1700]
    for line in block.splitlines():
        stripped = line.strip()
        if stripped.startswith("model_fill ="):
            assert stripped == "model_fill = host_fill_pct", (
                f"cross-check must only adopt the host figure: {stripped}")
        if stripped.startswith("fill_pct ="):
            assert stripped == "fill_pct = _effective_fill(model_fill, float(_tokens))", (
                f"cross-check must derive the effective fill from the host figure: {stripped}")


def test_disagreement_records_both_values_and_the_window_source(source_view):
    block = source_view[source_view.index("if host_fill_pct is not None:"):][:1200]
    for field in ("host_pct", "computed_pct", "window", "window_source"):
        assert field in block, f"disagreement must record {field}"


def test_threshold_is_wide_enough_to_ignore_rounding(source_view):
    """Denominator errors are multiples; rounding is noise. Only the first matters."""
    assert "abs(_ours - host_fill_pct) > 0.10" in source_view


def test_gate_still_requires_freshness_and_session_match(source_view):
    """An unmatched or stale host figure must not be treated as ground truth."""
    # Session match is required before the host figure is read at all.
    assert "if want_sid and live_sid == want_sid:" in source_view
    # Fresh readings (<10s) remain authoritative.
    assert "if age < 10:" in source_view
    # Older same-session readings may only inform the bounded sanity
    # override (<300s), never authoritative adoption.
    assert "host_fill_age_s < 300" in source_view


def test_crosscheck_is_silent_without_a_host_figure(source_view):
    """No live-fill means no opinion, not a crash and not a default."""
    assert "host_fill_pct = None" in source_view
    assert "host_disagreement = None" in source_view
    assert "if host_fill_pct is not None:" in source_view


def test_disagreement_is_persisted_for_consumers(source_view):
    assert '"host_disagreement": host_disagreement,' in source_view


def test_crosscheck_cannot_raise_into_the_caller(source_view):
    block = source_view[source_view.index("if host_fill_pct is not None:"):][:2000]
    assert "except (TypeError, ValueError):" in block


# --- the comparison arithmetic ---------------------------------------------

def _disagrees(ours, host):
    return abs(ours - host) > 0.10


def test_the_reporters_shape_is_caught():
    """~178k tokens: 19% against a real 1M window, 89% against a wrong 200k one.

    The contradiction guard cannot catch this (178k fits inside 200k), which is
    exactly the gap this layer closes.
    """
    assert _disagrees(0.89, 0.19) is True


def test_rounding_noise_does_not_fire():
    assert _disagrees(0.190, 0.195) is False
    assert _disagrees(0.50, 0.55) is False


def test_boundary_is_exclusive():
    assert _disagrees(0.30, 0.20) is False, "exactly 10 points is not a denominator error"
    assert _disagrees(0.31, 0.20) is True
