"""A ledger that still holds Claude transcripts never feeds another runtime's anchor.

Older versions counted Claude transcripts under other runtimes. Invented rows only:
heavy Claude work in January, the runtime's own light work from March on.
"""
import json
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "token-optimizer" / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _activity_fixtures import stamp_activity  # noqa: E402
import measure  # noqa: E402

OTHERS = ["opencode", "devin", "hermes", "copilot", "cursor", "antigravity", "grok"]
PREFIXED = ["copilot", "cursor", "antigravity", "grok"]
COLUMNS = ("jsonl_path", "date", "input_tokens", "output_tokens", "api_calls", "message_count",
           "cache_hit_rate", "model_usage_json")


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    monkeypatch.setattr(measure, "SNAPSHOT_DIR", tmp_path)
    monkeypatch.setattr(measure, "TRENDS_DB", tmp_path / "trends.db")
    monkeypatch.setattr(measure, "CLAUDE_DIR", tmp_path / "claude")
    monkeypatch.setattr(measure, "_SESSION_WEIGHT_MIN_ANCHOR_SESSIONS", 2)
    monkeypatch.setattr(measure, "_AFTER_MIN_SESSIONS", 1)
    return tmp_path / "workload_anchor.json"


def _add(rows):
    conn = measure._init_trends_db()
    for path, day, tokens in rows:
        conn.execute("INSERT OR REPLACE INTO session_log (%s) VALUES (?,?,?,?,?,?,?,?)" % ",".join(COLUMNS),
                     (path, day, tokens, 10, 1, 1, 0, '{"opus":%d}' % (tokens + 10)))
    stamp_activity(conn)
    conn.commit()
    conn.close()


def _leaked():
    _add([("/home/x/.claude/projects/p/s%d.jsonl" % n, "2025-01-01", 900000) for n in range(3)])
    _add([("/home/x/.claude/projects/p/late.jsonl", "2025-05-03", 900000)])


def _own(runtime):
    _add([("%s:m%d" % (runtime, n), "2025-03-01", 1000) for n in range(3)])
    _add([("%s:n%d" % (runtime, n), "2025-05-02", 1000) for n in range(3)])


def _figure(monkeypatch, runtime):
    monkeypatch.setattr(measure, "detect_runtime", lambda: runtime)
    return measure._session_weight_pool_savings("2025-05-01", days=30)


@pytest.mark.parametrize("runtime", OTHERS)
def test_the_anchor_and_the_figure_come_from_the_runtimes_own_rows(ledger, monkeypatch, runtime):
    _leaked()
    _own(runtime)
    figure = _figure(monkeypatch, runtime)
    saved = json.loads(ledger.read_text())
    assert (saved["month"], saved["metrics"]["sessions"], saved["runtime"]) == ("2025-03", 3, runtime)
    assert figure["anchor_month"] == "2025-03"
    assert figure["sessions"] == 3  # the late Claude session is not in "now" either


@pytest.mark.parametrize("runtime", OTHERS)
def test_only_leaked_rows_freeze_nothing(ledger, monkeypatch, runtime):
    _leaked()
    assert _figure(monkeypatch, runtime) is None
    assert not ledger.exists()


@pytest.mark.parametrize("runtime", OTHERS)
def test_a_rebuild_and_the_next_figure_start_clean(ledger, monkeypatch, runtime):
    monkeypatch.setattr(measure, "detect_runtime", lambda: runtime)
    _leaked()
    _own(runtime)
    _figure(monkeypatch, runtime)
    # what the version before this rule froze from the same ledger, stamped as its own
    saved = json.loads(ledger.read_text())
    ledger.write_text(json.dumps(dict(saved, month="2025-01", runtime=runtime)))
    kept = ledger.with_name("baseline_state.json")
    kept.write_text("{}")
    measure.collect_sessions(days=30, quiet=True, rebuild=True)
    assert not ledger.exists() and kept.read_text() == "{}"
    _own(runtime)  # stands for the runtime's own sessions being collected again
    assert _figure(monkeypatch, runtime)["anchor_month"] == "2025-03"
    assert json.loads(ledger.read_text())["month"] == "2025-03"


@pytest.mark.parametrize("runtime", PREFIXED)
def test_a_prefixed_rebuild_leaves_the_leaked_rows_in_the_ledger(ledger, monkeypatch, runtime):
    """Why "wait for a rebuild" cannot be the rule: these wipe their own keys only."""
    monkeypatch.setattr(measure, "detect_runtime", lambda: runtime)
    _leaked()
    measure.collect_sessions(days=30, quiet=True, rebuild=True)
    conn = sqlite3.connect(str(measure.TRENDS_DB))
    assert conn.execute("SELECT COUNT(*) FROM session_log WHERE jsonl_path LIKE '%.jsonl'").fetchone()[0] == 4
    conn.close()


@pytest.mark.parametrize("runtime", OTHERS)
def test_an_ordinary_refresh_keeps_the_leaked_rows_and_the_anchor(ledger, monkeypatch, runtime):
    monkeypatch.setattr(measure, "detect_runtime", lambda: runtime)
    _leaked()
    ledger.write_text("{}")
    measure.collect_sessions(days=30, quiet=True)
    conn = sqlite3.connect(str(measure.TRENDS_DB))
    assert conn.execute("SELECT COUNT(*) FROM session_log").fetchone()[0] == 4
    conn.close()
    assert ledger.read_text() == "{}"


@pytest.mark.parametrize("runtime", ["claude", "codex"])
@pytest.mark.parametrize("rebuild", [True, False])
def test_claude_and_codex_never_lose_their_anchor(ledger, monkeypatch, runtime, rebuild):
    monkeypatch.setattr(measure, "detect_runtime", lambda: runtime)
    monkeypatch.setattr(measure.codex_session, "find_all_jsonl_files", lambda days: [])
    ledger.write_text('{"month": "2025-01", "activity_basis": 1}')
    measure.collect_sessions(days=30, quiet=True, rebuild=rebuild)
    assert ledger.read_text() == '{"month": "2025-01", "activity_basis": 1}'


@pytest.mark.parametrize("runtime", ["claude", "codex"])
def test_claude_and_codex_still_count_their_transcripts(ledger, monkeypatch, runtime):
    _leaked()
    _own(runtime)
    figure = _figure(monkeypatch, runtime)
    assert figure["anchor_month"] == "2025-01" and figure["sessions"] == 4


@pytest.mark.parametrize("runtime", OTHERS)
@pytest.mark.parametrize("path,counted", [
    ("C:\\Users\\x\\.claude\\projects\\p\\s.jsonl", False),
    ("/relocated/home/projects/p/s.jsonl", False),
    ("/s/own.jsonl", True), ("thing:projects", True), (None, True)])
def test_only_the_shape_the_old_finder_stored_is_left_out(ledger, monkeypatch, runtime, path, counted):
    monkeypatch.setattr(measure, "detect_runtime", lambda: runtime)
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE t (jsonl_path TEXT)")
    conn.execute("INSERT INTO t VALUES (?)", (path,))
    from _measure import own_price_card
    sql = "SELECT COUNT(*) FROM t WHERE 1 " + own_price_card.own_rows_sql(measure)
    assert conn.execute(sql).fetchone()[0] == int(counted)
    conn.close()
