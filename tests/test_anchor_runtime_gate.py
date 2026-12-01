"""A pre-install anchor is built and pinned only where its transcripts belong."""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "token-optimizer" / "scripts"))
import measure  # noqa: E402
from _measure import own_price_card as card  # noqa: E402

WINDOW = ("2031-01-01", "2031-01-31")


@pytest.fixture
def anchor(tmp_path, monkeypatch):
    monkeypatch.setattr(measure, "SNAPSHOT_DIR", tmp_path)
    monkeypatch.setattr(measure, "CLAUDE_DIR", tmp_path / "claude")
    monkeypatch.setattr(measure, "_pretool_window", lambda: WINDOW)
    monkeypatch.setattr(measure, "_SESSION_WEIGHT_MIN_ANCHOR_SESSIONS", 1)
    return tmp_path / measure._PRETOOL_ANCHOR_FILE


def _half_built(path, status="building"):
    metrics = dict(card._blank(), sessions=9, api_calls=9, flat_usd=1.0, model_classes={})
    path.write_text(json.dumps({"status": status, "window": list(WINDOW), "activity_basis": 1, "seen": [],
                                "rates": measure._WEIGHT_POOL_FLAT_RATES, "cursor": 1, "metrics": metrics}))
    return path.read_bytes()


@pytest.mark.parametrize("runtime", ["opencode", "grok", "copilot", "devin", "hermes", "cursor",
                                     "antigravity", "unknown"])
@pytest.mark.parametrize("status", [None, "building", "pinned"])
def test_another_runtime_writes_no_anchor(anchor, monkeypatch, runtime, status):
    monkeypatch.setattr(measure, "detect_runtime", lambda: runtime)
    before = _half_built(anchor, status) if status else None
    assert measure._pretool_anchor_step(0.0) == "unavailable"
    assert (anchor.read_bytes() if anchor.exists() else None) == before


def _stored(path, status):
    """An anchor an earlier version left on disk, complete enough to be used."""
    metrics = dict(card._blank(), sessions=9, usd=1.0, tokens=9.0, flat_usd=1.0, api_calls=9, messages=9)
    path.write_text(json.dumps({"status": status, "window": list(WINDOW), "activity_basis": 1, "metrics": metrics,
                                "rates": measure._WEIGHT_POOL_FLAT_RATES, "label": "%s to %s" % WINDOW}))


OTHERS = ["opencode", "grok", "copilot", "devin", "hermes", "cursor", "antigravity", "unknown"]


@pytest.mark.parametrize("runtime,served", [(r, False) for r in OTHERS] + [("claude", True), ("codex", True)])
def test_a_pinned_anchor_on_disk_is_served_only_to_its_own_runtimes(anchor, monkeypatch, runtime, served):
    monkeypatch.setattr(measure, "detect_runtime", lambda: runtime)
    _stored(anchor, "pinned")
    before = anchor.read_bytes()
    assert bool(measure._pinned_workload_anchor()) is served
    assert anchor.read_bytes() == before


@pytest.mark.parametrize("runtime,pending", [(r, None) for r in OTHERS] + [("claude", "building"), ("codex", "building")])
def test_a_half_built_anchor_is_announced_only_to_its_own_runtimes(anchor, monkeypatch, runtime, pending):
    from _measure import baseline_provenance
    monkeypatch.setattr(measure, "detect_runtime", lambda: runtime)
    _stored(anchor, "building")
    before = anchor.read_bytes()
    seen = baseline_provenance.transformation(
        measure, {"window": {"start": WINDOW[0], "end": WINDOW[1]}}, {"anchor_month": "2031-01"})
    assert seen["anchor"] == "calendar_month" and seen["pending_anchor"] == pending
    assert anchor.read_bytes() == before


@pytest.mark.parametrize("runtime", ["claude", "codex"])
def test_claude_and_codex_still_finish_a_half_built_anchor(anchor, monkeypatch, runtime):
    monkeypatch.setattr(measure, "detect_runtime", lambda: runtime)
    monkeypatch.setattr(measure.codex_session, "find_all_jsonl_files", lambda days: [])
    _half_built(anchor)
    assert measure._pretool_anchor_step(0.0) == "pinned"
    assert json.loads(anchor.read_text())["status"] == "pinned"


def _frozen(path, month="2031-01", **extra):
    """A month anchor with nine sessions, as an earlier version wrote it (no runtime)."""
    metrics = dict(card._blank(), sessions=9, usd=1.0, tokens=9.0, flat_usd=1.0, api_calls=9, messages=9)
    path.write_text(json.dumps(dict({"month": month, "metrics": metrics, "activity_basis": 1,
                                     "rates": measure._WEIGHT_POOL_FLAT_RATES}, **extra)))
    return metrics


def _claude_row_ledger(folder, monkeypatch):
    import sqlite3
    monkeypatch.setattr(measure, "TRENDS_DB", folder / "trends.db")
    with sqlite3.connect(folder / "trends.db") as conn:
        conn.execute("CREATE TABLE session_log (id INTEGER PRIMARY KEY, jsonl_path TEXT)")
        conn.execute("INSERT INTO session_log(jsonl_path) VALUES ('/u/.claude/projects/-p/demo.jsonl')")


def _own():
    return dict(card._blank(), sessions=4, usd=2.0, tokens=4.0, flat_usd=2.0, api_calls=4, messages=4)


@pytest.fixture
def frozen_path(anchor):
    return anchor.with_name("workload_anchor.json")


@pytest.mark.parametrize("stamp", [None, "claude", "codex", "other"])
@pytest.mark.parametrize("runtime", OTHERS)
def test_a_month_anchor_that_is_not_this_runtimes_own_is_replaced(frozen_path, monkeypatch, runtime, stamp):
    monkeypatch.setattr(measure, "detect_runtime", lambda: runtime)
    # An unstamped anchor is another runtime's only when the ledger cannot vouch for it:
    # here it still holds a Claude transcript row an older version booked.
    _claude_row_ledger(frozen_path.parent, monkeypatch)
    _frozen(frozen_path, **({"runtime": stamp} if stamp else {}))
    assert measure._stable_workload_anchor(_own(), "2031-03") == (_own(), "2031-03")
    saved = json.loads(frozen_path.read_text())
    assert (saved["runtime"], saved["month"], saved["metrics"]["sessions"]) == (runtime, "2031-03", 4)


@pytest.mark.parametrize("runtime", OTHERS)
def test_a_foreign_month_anchor_is_not_shown_when_there_is_too_little_to_replace_it(frozen_path, monkeypatch, runtime):
    monkeypatch.setattr(measure, "detect_runtime", lambda: runtime)
    _claude_row_ledger(frozen_path.parent, monkeypatch)
    _frozen(frozen_path)
    assert measure._stable_workload_anchor(None, "2031-03") == (None, "2031-03")


@pytest.mark.parametrize("runtime", OTHERS)
def test_a_runtime_keeps_the_month_anchor_it_wrote_itself(frozen_path, monkeypatch, runtime):
    monkeypatch.setattr(measure, "detect_runtime", lambda: runtime)
    measure._stable_workload_anchor(_own(), "2031-01")
    before = frozen_path.read_bytes()
    later = dict(_own(), sessions=9)
    assert measure._stable_workload_anchor(later, "2031-03")[1] == "2031-01"
    assert frozen_path.read_bytes() == before


@pytest.mark.parametrize("own_stamp", [False, True])
@pytest.mark.parametrize("runtime", ["claude", "codex"])
def test_claude_and_codex_keep_their_month_anchor_byte_for_byte(frozen_path, monkeypatch, runtime, own_stamp):
    monkeypatch.setattr(measure, "detect_runtime", lambda: runtime)
    metrics = _frozen(frozen_path, **({"runtime": runtime} if own_stamp else {}))
    before = frozen_path.read_bytes()
    assert measure._stable_workload_anchor(_own(), "2031-03") == (metrics, "2031-01")
    assert frozen_path.read_bytes() == before


@pytest.mark.parametrize("runtime,other", [("claude", "codex"), ("codex", "claude"), ("claude", "other")])
def test_claude_and_codex_replace_a_month_anchor_another_runtime_stamped(frozen_path, monkeypatch, runtime, other):
    monkeypatch.setattr(measure, "detect_runtime", lambda: runtime)
    _frozen(frozen_path, runtime=other)
    before = frozen_path.read_bytes()
    assert measure._stable_workload_anchor(_own(), "2031-03") == (_own(), "2031-03")
    assert json.loads(frozen_path.read_text())["runtime"] == runtime
    assert frozen_path.with_name("workload_anchor.%s.json" % other).read_bytes() == before


@pytest.mark.parametrize("runtime", ["claude", "codex"])
def test_a_new_month_anchor_says_which_runtime_wrote_it(frozen_path, monkeypatch, runtime):
    monkeypatch.setattr(measure, "detect_runtime", lambda: runtime)
    measure._stable_workload_anchor(_own(), "2031-01")
    assert json.loads(frozen_path.read_text())["runtime"] == runtime
