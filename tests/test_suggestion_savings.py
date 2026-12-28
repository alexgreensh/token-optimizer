"""Next-prompt guesses that were not made: what one skipped guess is credited.

Synthetic transcripts only.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "skills" / "token-optimizer" / "scripts"
MODULE = REPO / "desktop" / "token-optimizer-desktop"
SID = "11111111-2222-4333-8444-555555555555"
MODEL = "claude-opus-4-6"


def at(minute, second=0):
    return int(datetime(2026, 4, 10, 10, minute, second, tzinfo=timezone.utc).timestamp() * 1000)


def reply(minute, context, *, model=MODEL, side=False, msg_id=None):
    return {"type": "assistant", "timestamp": f"2026-04-10T10:{minute:02d}:00Z", "isSidechain": side, "message": {
        "id": msg_id or f"msg-{minute}-{side}", "model": model, "content": [{"type": "text", "text": "secret words"}],
        "usage": {"input_tokens": 10, "output_tokens": 9, "cache_read_input_tokens": context - 110, "cache_creation_input_tokens": 100}}}


@pytest.fixture()
def home(tmp_path):
    root = tmp_path / "claude"
    (root / "projects" / "p").mkdir(parents=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE", "TOKEN_OPTIMIZER"))}
    env.update(HOME=str(tmp_path), CLAUDE_CONFIG_DIR=str(root), TOKEN_OPTIMIZER_SNAPSHOT_DIR=str(tmp_path / "data"),
               TOKEN_OPTIMIZER_RUNTIME="claude", TOKEN_OPTIMIZER_PRICING_TIER="anthropic")
    return tmp_path, env


def write(home, records, sid=SID):
    (home[0] / "claude" / "projects" / "p" / f"{sid}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records))


def book(home, skips):
    done = subprocess.run([sys.executable, str(SCRIPTS / "measure.py"), "mod-action"], env=home[1], text=True, timeout=60,
                          input=json.dumps({"action": "suggestions-skipped", "skips": skips}), capture_output=True)
    return json.loads(done.stdout.strip().splitlines()[-1]), done.returncode


def rows(home):
    import sqlite3
    found = list((home[0] / "data").rglob("trends.db"))
    if not found:
        return []
    conn = sqlite3.connect(found[0])
    try:
        return conn.execute("SELECT tokens_saved, cost_saved_usd, session_uuid, detail FROM savings_events "
                            "WHERE event_type='suggestion_skipped_estimated' ORDER BY timestamp").fetchall()
    finally:
        conn.close()


def test_a_skip_is_the_last_main_answers_context_at_the_read_price_once(home):
    write(home, [reply(1, 40000), reply(2, 100000), reply(3, 900000, side=True), reply(9, 150000)])
    skips = [{"sid": SID, "at": at(4)}, {"sid": SID, "at": at(9, 5)}]
    first, code = book(home, skips)
    assert (first["ok"], first["inserted"], code) == (True, 2, 0)
    again, _ = book(home, skips)
    assert again["ok"] and again["inserted"] == 0
    got = rows(home)
    assert [r[0] for r in got] == [100000, 150000]
    # Opus 4.6 reads cost $0.50 per million tokens.
    assert [r[1] for r in got] == [pytest.approx(0.05), pytest.approx(0.075)]
    assert all(json.loads(r[3])["tier"] == "estimated" and "secret" not in r[3] for r in got)


def test_nothing_is_invented(home):
    write(home, [reply(5, 40000), reply(6, 50000, model="unknown-model")])
    skips = [{"sid": SID, "at": at(4)}, {"sid": SID, "at": at(7)}, {"sid": "no-such-session", "at": at(7)}]
    result, _ = book(home, skips)
    assert result["ok"] and result["inserted"] == 0 and result["unpriced"] == 3
    assert rows(home) == []


@pytest.mark.parametrize("skips", [
    None, [], "x", [{"sid": "../../etc", "at": 5}], [{"sid": SID}], [{"sid": SID, "at": True}], [{"sid": SID, "at": -1}],
    [{"sid": SID, "at": 10 ** 20}], [{"sid": SID, "at": 1}] * 201])
def test_a_damaged_receipt_is_refused_whole(skips):
    sys.path.insert(0, str(SCRIPTS))
    from _measure import suggestion_savings
    assert suggestion_savings._skips({"skips": skips}) is None


def test_the_line_reaches_the_summary_and_the_pilot_report(home):
    write(home, [reply(1, 200000)])
    now = int(datetime.now(timezone.utc).timestamp() * 1000)
    assert book(home, [{"sid": SID, "at": now}])[0]["inserted"] == 1
    code = ("import sys,json;sys.path.insert(0,sys.argv[1]);import measure as m;from _measure import lever_savings as l;"
            "c=m._init_trends_db();s=l.summarize(m,c,'2000-01-01',reconcile=False);"
            "print(json.dumps([s['suggestion_pause'],l.format_pilot_line(next(x for x in l.pilot_levers({'lever_savings':s}) if x['key']=='suggestion_pause'))]))")
    done = subprocess.run([sys.executable, "-c", code, str(SCRIPTS)], env=home[1], text=True, capture_output=True, timeout=60)
    assert done.returncode == 0, done.stderr[-800:]
    entry, line = json.loads(done.stdout.strip().splitlines()[-1])
    assert (entry["tier"], entry["events"], entry["tokens_saved"]) == ("estimated", 1, 200000)
    assert line == "Unused prompt guesses: $0.10 [estimated]"


def test_the_module_and_the_ledger_use_the_same_words():
    sys.path.insert(0, str(SCRIPTS))
    from _measure import suggestion_savings
    hooks = (MODULE / "hooks" / "suggestions.ts").read_text(encoding="utf-8")
    assert f"action: '{suggestion_savings.ACTION}'" in hooks
    at_once = int(re.search(r"BOOK_AT_ONCE = (\d+)", hooks).group(1))
    assert at_once <= suggestion_savings.MAX_SKIPS
    assert at_once * len(json.dumps({"sid": SID, "at": at(1)})) < 65536
    assert suggestion_savings.LABEL in (SCRIPTS.parent / "assets" / "lever_savings.js").read_text(encoding="utf-8")
