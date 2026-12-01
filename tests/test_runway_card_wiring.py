"""The runway card is gated on `data.runway` in the dashboard template.

Two generators build a dashboard payload. The card was added to only one of them,
so the CLI wrote a page whose template contained the card and whose payload never
carried the key: the template's `if (rw && rw.available ...)` guard then rendered
nothing, which is indistinguishable from the feature being switched off. It shipped
that way and no test noticed, because every test asserted on the function that
computes the snapshot rather than on the payload the page actually receives.

These tests assert the wiring, not the arithmetic.
"""
from helpers.measure_split import measure_source as _split_measure_source

import ast
import re
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "skills" / "token-optimizer" / "scripts"
ASSETS = ROOT / "skills" / "token-optimizer" / "assets"


def _assigned_dict_keys(func: ast.FunctionDef) -> set:
    """Every key of every dict literal assigned to a bare name `data` in `func`."""
    keys = set()
    for node in ast.walk(func):
        if not isinstance(node, ast.Assign) or not isinstance(node.value, ast.Dict):
            continue
        if not any(isinstance(t, ast.Name) and t.id == "data" for t in node.targets):
            continue
        for k in node.value.keys:
            if isinstance(k, ast.Constant) and isinstance(k.value, str):
                keys.add(k.value)
    return keys


def _func(name: str) -> ast.FunctionDef:
    tree = ast.parse(_split_measure_source(SCRIPTS / "measure.py"))
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return node
    raise AssertionError(f"{name} not found in measure.py")


def test_every_dashboard_generator_puts_runway_in_its_payload():
    for name in ("generate_dashboard", "generate_standalone_dashboard"):
        assert "runway" in _assigned_dict_keys(_func(name)), (
            f"{name} builds a dashboard payload without a 'runway' key, so the "
            f"card silently renders nothing in the page it produces"
        )


def test_template_reads_runway_from_the_payload():
    html = (ASSETS / "dashboard.html").read_text(encoding="utf-8")
    assert "data.runway" in html, "template no longer reads data.runway"


def test_runway_card_lives_on_savings_only():
    """One definition, rendered by Savings. Trends lost its twin copy so the two never disagree."""
    html = (ASSETS / "dashboard.html").read_text(encoding="utf-8")
    assert html.count("function runwayCardHtml(") == 1, "expected one definition"
    start = html.index("function renderSavings(")
    assert "runwayCardHtml()" in html[start:start + 40000], "renderSavings does not render the runway card"
    start = html.index("function renderTrends(")
    end = html.index("\n  function ", start + 10)
    assert "runwayCardHtml()" not in html[start:end], "Trends renders a second copy of the limits card"


def test_runway_headline_carries_no_dark_glow():
    """`.metric-large` glows with --c-border-strong, which is dark in light mode."""
    html = (ASSETS / "dashboard.html").read_text(encoding="utf-8")
    start = html.index("function runwayCardHtml(")
    body = html[start:start + 12000]
    headline = re.search(r"metric-large[^>]*style=\"([^\"]*)\"", body)
    assert headline, "runway headline no longer uses .metric-large"
    assert "text-shadow:none" in headline.group(1), (
        "runway headline must cancel the inherited text-shadow"
    )


def test_runway_card_validates_numbers_before_rendering():
    """The template does not produce these numbers, so it must not trust them.

    The outer guard proves the payload SHAPE only. A window carrying a missing or
    non-numeric field would interpolate "NaN%" into the page, which is worse for
    the reader than the card not appearing at all.
    """
    html = (ASSETS / "dashboard.html").read_text(encoding="utf-8")
    start = html.index("function runwayCardHtml(")
    body = html[start:start + 12000]
    assert "isFinite(" in body, "runway card renders window numbers unvalidated"
    # Every interpolation must go through a coerced local, never the raw field.
    for raw in ("' + w.headroom_pct + '", "' + w.without_headroom_pct + '",
                "' + w.used_pct + '"):
        assert raw not in body, f"raw interpolation of {raw!r} bypasses validation"


def test_runway_usd_label_is_api_value_for_the_actual_window():
    """API-price savings belong to the actual window, without claiming a bill."""
    html = (ASSETS / "dashboard.html").read_text(encoding="utf-8")
    start = html.index("function runwayCardHtml(")
    body = html[start:start + 12000]
    assert "freed this " not in body, (
        "runway card still says 'freed this 5h' -- implies window-realized savings"
    )
    assert "freed weekly" not in body, (
        "runway card still says 'freed weekly' -- implies window-realized savings"
    )
    # The dishonest time-slice framing is gone.
    assert "pro-rata" not in body, (
        "runway card still labels the per-window USD as a pro-rata slice -- the "
        "time-slice proration was replaced by a real-span estimate"
    )
    assert "less than at your baseline this week (API prices)" in body and "without Token Optimizer" not in body, (  # never credited to TO
        "runway card must label the API-price estimate for the same work"
    )
    assert "Your plan may cover some or all of that usage" in body
