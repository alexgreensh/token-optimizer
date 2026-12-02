"""Since-install spend on the reference card, for the weekly limit card.

The since-install summary carries spend_usd and spend_basis, priced on the
current model reference card over sessions dated on or after install. Any
error, or no install date, omits both keys. It never raises.

Run: python3 -m pytest tests/test_install_spend.py -q
"""
import importlib
import json
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "skills" / "token-optimizer" / "scripts"
MODEL = "claude-opus-4-8"


@pytest.fixture()
def m(monkeypatch, tmp_path):
    monkeypatch.setenv("TOKEN_OPTIMIZER_SNAPSHOT_DIR", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("CLAUDE_MODEL", raising=False)
    (tmp_path / "home").mkdir()
    sys.path.insert(0, str(SCRIPTS))
    sys.modules.pop("measure", None)
    mod = importlib.import_module("measure")
    importlib.reload(mod)
    mod._init_trends_db().close()
    yield mod
    sys.modules.pop("measure", None)


def _install(m, days_ago):
    ts = (datetime.now() - timedelta(days=days_ago)).isoformat()
    (m.SNAPSHOT_DIR / "snapshot_before.json").write_text(
        json.dumps({"timestamp": ts, "totals": {"estimated_total": 0}}))


def _session(m, name, days_ago, fresh, out):
    day = (datetime.now() - timedelta(days=days_ago)).date().isoformat()
    usage = {day: {MODEL: {"fresh_input": fresh, "output": out}}}
    conn = sqlite3.connect(str(m.TRENDS_DB))
    conn.execute(
        "INSERT INTO session_log (jsonl_path,date,input_tokens,output_tokens,daily_usage_json) "
        "VALUES (?,?,?,?,?)", (name, day, fresh, out, json.dumps(usage)))
    conn.commit()
    conn.close()


def _reference_usd(m, fresh, out):
    # The reference card prices an older Opus at today's Opus family rates.
    rates = m._routing_class_rates(m._routing_reference_model("opus"))
    return (fresh * rates["fresh_input"] + out * rates["output"]) / 1_000_000.0


def _fields(m):
    from _measure import install_spend
    return install_spend.fields(m, m._install_date())


def test_spend_counts_only_sessions_since_install_on_reference_card(m):
    _install(m, 10)
    _session(m, "before.jsonl", 40, 9_000_000, 900_000)
    _session(m, "after.jsonl", 3, 2_000_000, 100_000)
    got = _fields(m)
    assert got == {"spend_usd": round(_reference_usd(m, 2_000_000, 100_000), 2),
                   "spend_basis": "reference card"}
    assert got["spend_usd"] > 0


def test_since_install_summary_carries_the_spend(m):
    _install(m, 10)
    _session(m, "after.jsonl", 3, 2_000_000, 100_000)
    summary = m._savings_since_install()
    assert summary is not None
    assert summary["spend_usd"] == round(_reference_usd(m, 2_000_000, 100_000), 2)
    assert summary["spend_basis"] == "reference card"


def test_no_install_date_omits_the_keys(m):
    from _measure import install_spend
    _session(m, "after.jsonl", 3, 2_000_000, 100_000)
    assert install_spend.fields(m, None) == {}
    assert install_spend.fields(m, "") == {}


def test_no_sessions_omits_the_keys(m):
    _install(m, 10)
    assert _fields(m) == {}


def test_error_omits_the_keys_and_never_raises(m, monkeypatch):
    _install(m, 10)
    _session(m, "after.jsonl", 3, 2_000_000, 100_000)

    def boom(*a, **k):
        raise RuntimeError("priced window failed")

    monkeypatch.setattr(m, "_price_parent_window", boom)
    assert _fields(m) == {}
    summary = m._savings_since_install()
    assert summary is None or ("spend_usd" not in summary and "spend_basis" not in summary)
