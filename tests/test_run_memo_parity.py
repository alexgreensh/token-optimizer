"""A report command prints the same bytes with the memo on and off.

Each run is its own process on a frozen clock, over one seeded home that is put
back at the same path before every run: the commands write to it, and their
output names paths. The output is not normalised. Two inputs are
fixed instead, the same way in both modes: the clock, and other processes, which
cannot start. The dashboard lists the machine's own processes and their ages, and
leaves a background refresh on the real clock that writes to the home later.
"""
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from _archive_fixtures import confirm_archive

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "token-optimizer" / "scripts"
sys.path.insert(0, str(SCRIPTS))

from _measure.usage_coverage import read_collect_coverage  # noqa: E402

NOW = datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc)
INSTALL = NOW - timedelta(days=60)
UUID = "{:08d}-1111-4222-8333-444444444444".format
CLAUDE_OLD, CLAUDE_NEW, CODEX = "claude-opus-4-8", "claude-opus-5-5", "gpt-5.6"

# Runs one command of measure.py. argv: scripts dir, "on" or "off", NOW, report
# file, command. Reports what the memo did, so "equal" cannot mean "never used".
CHILD = r'''
import sys, time, datetime as dt, json
scripts, mode, now, report = sys.argv[1:5]
now = float(now)
time.time = lambda: now
time.time_ns = lambda: int(now * 1e9)
Real = dt.datetime
class Meta(type(Real)):
    def __instancecheck__(cls, obj): return isinstance(obj, Real)
class Frozen(Real, metaclass=Meta):
    @classmethod
    def now(cls, tz=None): return Real.fromtimestamp(now, tz)
    @classmethod
    def utcnow(cls): return Real.fromtimestamp(now, dt.timezone.utc).replace(tzinfo=None)
    @classmethod
    def today(cls): return Real.fromtimestamp(now)
Frozen.__name__ = Frozen.__qualname__ = Frozen.__module__ = "datetime"  # the page build pickles dates by that name
dt.datetime = Frozen
sys.path.insert(0, scripts)
sys.argv = [scripts + "/measure.py"] + sys.argv[5:]
import subprocess
class NoProcess(subprocess.Popen):
    def __init__(self, *args, **kwargs):
        raise FileNotFoundError("no other process starts in this test")
    def __del__(self, *args):
        pass
subprocess.Popen = NoProcess
from _measure import run_memo
if mode == "off":
    run_memo.begin = lambda args: args
kept = {}
def end(real=run_memo.end):
    if run_memo._run is not None:
        for name, values in run_memo._run.tables.items():
            kept[name] = kept.get(name, 0) + len(values)
    real()
run_memo.end = end
import runpy
code = 0
try:
    runpy.run_path(scripts + "/measure.py", run_name="__main__")
except SystemExit as stop:
    code = stop.code
sys.stdout.flush()
with open(report, "w") as out:
    json.dump({"code": code or 0, "kept": kept}, out)
'''


def _iso(when):
    return when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _turn(when, number, model, *, sidechain=False, tool=None):
    content = [{"type": "text", "text": "ok"}]
    if tool:
        content.append({"type": "tool_use", "id": f"toolu_{number:06d}", "name": tool, "input": {"command": "ls"}})
    return {"type": "assistant", "timestamp": _iso(when), "requestId": f"req_{number:06d}", "isSidechain": sidechain,
            "message": {"id": f"msg_{number:06d}", "model": model, "content": content, "usage": {
                "input_tokens": 900 + number, "output_tokens": 300 + number, "cache_read_input_tokens": 40_000 + number,
                "cache_creation_input_tokens": 5_000,
                "cache_creation": {"ephemeral_1h_input_tokens": 2_000, "ephemeral_5m_input_tokens": 3_000}}}}


def _transcript(path, start, first, model, turns=12, sidechain=False, archived=False):
    records = [{"type": "user", "timestamp": _iso(start), "isSidechain": sidechain, "message": {"content": "start"}}]
    for i in range(turns):
        when = start + timedelta(minutes=i + 1)
        records.append(_turn(when, first + i, model, sidechain=sidechain,
                             tool=("mcp__github__search" if archived else "Bash") if i % 3 == 0 else None))
        if i % 3 == 0:
            records.append({"type": "user", "timestamp": _iso(when + timedelta(seconds=5)), "isSidechain": sidechain,
                            "message": {"content": [{"type": "tool_result", "tool_use_id": f"toolu_{first + i:06d}",
                                                     "content": "[Full result archived (9,000 chars)]" if archived and i == 0
                                                     else "line of output\n" * (400 + i)}]}})
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
    stamp = (start + timedelta(minutes=turns + 1)).timestamp()
    os.utime(path, (stamp, stamp))


def _env(home, runtime):
    keep = {k: v for k, v in os.environ.items() if k in ("PATH", "SYSTEMROOT", "TEMP", "TMP", "COMSPEC", "PATHEXT")}
    return {**keep, "HOME": str(home), "USERPROFILE": str(home), "CLAUDE_CONFIG_DIR": str(home / ".claude"),
            "CODEX_HOME": str(home / ".codex"), "TOKEN_OPTIMIZER_SNAPSHOT_DIR": str(home / "snap"),
            "TOKEN_OPTIMIZER_RUNTIME": runtime, "TOKEN_OPTIMIZER_NO_PROC_SCAN": "1", "PYTHONHASHSEED": "0",
            "PYTHONIOENCODING": "utf-8", "PYTHONDONTWRITEBYTECODE": "1", "TZ": "UTC"}


def _run(home, runtime, mode, *command, errors=None):
    report = home.parent / "report.json"
    done = subprocess.run(
        [sys.executable, "-c", CHILD, str(SCRIPTS), mode, str(NOW.timestamp()), str(report), *command],
        env=_env(home, runtime), cwd=str(home), capture_output=True, stdin=subprocess.DEVNULL, timeout=300)
    assert report.is_file(), done.stderr.decode("utf-8", "replace")[-2000:]
    result = json.loads(report.read_text())
    report.unlink()
    if errors is not None:
        errors.append(done.stderr.decode("utf-8", "replace")[-500:])
    return done.stdout, result


def _collect_all(home, projects, runs=5):
    """A collect can stop early on a slow machine, for one after 15 s of reading, and the next goes on from there.

    Every session has to arrive within a few runs. If not, the message says how each run ended."""
    written = {str(path) for path in projects.glob("*.jsonl")}
    ended = []
    for _ in range(runs):
        errors = []
        _, result = _run(home, "claude", "off", "collect", "--days", "120", "--quiet", errors=errors)
        conn = sqlite3.connect(home / "snap" / "trends.db")
        missing = written - {row[0] for row in conn.execute("SELECT jsonl_path FROM session_log")}
        coverage = read_collect_coverage(conn)
        conn.close()
        if not missing:
            return
        ended.append(f"{len(missing)} missing, exit {result['code']}, {coverage['reason']}, stderr {errors[0]!r}")
    raise AssertionError(f"not all of {len(written)} sessions are collected after {runs} runs: " + "; ".join(ended))


def _seed(home):
    projects = home / ".claude" / "projects" / "-repo"
    (home / ".codex").mkdir(parents=True)
    (home / "snap").mkdir()
    (home / "snap" / "snapshot_before.json").write_text(json.dumps(
        {"timestamp": INSTALL.replace(tzinfo=None).isoformat(), "totals": {"estimated_total": 0}}))
    # A limits reading, so that the dashboard shows the dollars of its 7-day window.
    (home / ".claude" / "token-optimizer").mkdir(parents=True)
    (home / ".claude" / "token-optimizer" / "rate-limits.json").write_text(json.dumps({
        "timestamp": int(NOW.timestamp() * 1000), "five_hour": {"used_percentage": 20},
        "seven_day": {"used_percentage": 40, "resets_at": int((NOW + timedelta(hours=6)).timestamp())}}))
    # Two eras: before and after the install, each with its own model.
    sessions = [(UUID(i + 1), NOW - timedelta(days=days), CLAUDE_OLD if days > 60 else CLAUDE_NEW)
                for i, days in enumerate((85, 80, 75, 70, 40, 30, 20, 12, 6, 3))]
    for i, (sid, start, model) in enumerate(sessions):
        _transcript(projects / f"{sid}.jsonl", start, 1000 * (i + 1), model)
    # Enough daily sessions on each side of the install to be a baseline. They are short: the dashboard
    # prices its window only when the saving is at least 2% of the traffic.
    for day in [*range(62, 90), *range(2, 30)]:
        for n in range(2):
            sid, model = UUID(1000 + day * 10 + n), CLAUDE_OLD if day > 60 else CLAUDE_NEW
            _transcript(projects / f"{sid}.jsonl", NOW - timedelta(days=day, hours=2 + n), 200_000 + day * 100 + n * 50, model, turns=2)
    # A delegated session: a sub-agent transcript under its parent. The result the parent's event names was
    # archived inside the sub-agent, so that event scores on the sub-agent's turns.
    parent, start, model = sessions[-2]
    agent = projects / parent / "subagents" / "agent-a1b2c3d4.jsonl"
    _transcript(agent, start + timedelta(minutes=2), 90_000, model, turns=5, sidechain=True, archived=True)
    _collect_all(home, projects)
    conn = sqlite3.connect(home / "snap" / "trends.db")
    with conn:
        for i, (sid, start, model) in enumerate(sessions[4:]):
            stamp = _iso(start + timedelta(minutes=3))
            event = conn.execute(
                "INSERT INTO savings_events (timestamp, event_type, tokens_saved, cost_saved_usd, session_id,"
                " session_uuid, detail, model) VALUES (?,'tool_archive',?,?,?,?,?,?)",
                (stamp, 900_000 + i, 4.5, sid, sid, "replaced mcp__github__search (9,000 chars -> 400 chars)", model))
            confirm_archive(conn, event.lastrowid, sid)
            conn.execute("INSERT INTO compression_events (timestamp, session_id, feature, command_pattern, original_tokens,"
                         " compressed_tokens, verified, tier, model) VALUES (?,?,'bash_compress_git','git log',?,100,1,'measured',?)",
                         (stamp, sid, 4_000 + i, model))
        # A lean resume from one session into the next.
        (old, *_), (new, opened, model) = sessions[6], sessions[7]
        conn.execute("INSERT INTO savings_events (timestamp, event_type, tokens_saved, cost_saved_usd, session_id,"
                     " session_uuid, detail, model) VALUES (?,'resume_lean',20000,0.1,?,?,?,?)",
                     (_iso(opened - timedelta(minutes=2)), old, old, f"resume receiver={new}", model))
        # Codex rows beside the Claude ones.
        for i in range(4):
            when, sid = NOW - timedelta(days=5 + i), f"019a0000-0000-7000-8000-00000000000{i}"
            usage = json.dumps({CODEX: 60_000 + i})
            daily = json.dumps({when.strftime("%Y-%m-%d"): {CODEX: {"fresh_input": 9_000, "output": 2_000, "cache_read": 49_000}}})
            conn.execute("INSERT INTO session_log (jsonl_path, date, project, duration_minutes, input_tokens, output_tokens,"
                         " message_count, api_calls, cache_hit_rate, model_usage_json, all_model_usage_json, daily_usage_json,"
                         " session_uuid) VALUES (?,?,'repo',20,58000,2000,14,12,0.8,?,?,?,?)",
                         (str(home / ".codex" / "sessions" / f"{sid}.jsonl"), when.strftime("%Y-%m-%d"), usage, usage, daily, sid))
            conn.execute("INSERT INTO compression_events (timestamp, session_id, feature, command_pattern, original_tokens,"
                         " compressed_tokens, verified, tier, model) VALUES (?,?,'bash_compress_pipeline','cmd',3000,200,1,'measured',?)",
                         (_iso(when), sid, CODEX))
    conn.close()
    # A skill trimmed 25 days ago, valued over the requests since.
    (home / "snap" / "structural_trims.jsonl").write_text(json.dumps({
        "kind": "trim", "schema": 1, "component": "skills", "item": "big-skill", "scope": "global", "tokens_before": 900,
        "tokens_after": 0, "ts": _iso(NOW - timedelta(days=25)), "source": "apply_safe", "tier": "estimated",
        "evidence": "", "origin": "apply_safe", "batch": "", "note": "", "id": "parity-trim"}) + "\n")
    # Score and close the days (the dashboard closes them), then make two closed days too high and already
    # past the 7-day hold: the next dashboard itself corrects both, in one batch.
    _run(home, "claude", "off", "counted-backfill", "--quiet")
    _run(home, "claude", "off", *COMMANDS["dashboard"])
    # A session the log has not collected and nothing has scored yet: only a folder lookup finds it.
    late, opened = UUID(9999), NOW - timedelta(days=2, hours=1)
    _transcript(projects / f"{late}.jsonl", opened, 900_000, CLAUDE_NEW)
    conn = sqlite3.connect(home / "snap" / "trends.db")
    with conn:
        event = conn.execute(
            "INSERT INTO savings_events (timestamp, event_type, tokens_saved, cost_saved_usd, session_id,"
            " session_uuid, detail, model) VALUES (?,'tool_archive',880000,4.4,?,?,?,?)",
            (_iso(opened + timedelta(minutes=3)), late, late,
             "replaced mcp__github__search (9,000 chars -> 400 chars)", CLAUDE_NEW))
        confirm_archive(conn, event.lastrowid, late)
        days = [r[0] for r in conn.execute("SELECT day FROM counted_day_close ORDER BY day LIMIT 2")]
        for day in days:
            conn.execute("UPDATE counted_day_close SET usd = usd + 50 WHERE day = ?", (day,))
        held = {day: (NOW - timedelta(days=9)).strftime("%Y-%m-%d") for day in days}
        conn.execute("INSERT OR REPLACE INTO token_optimizer_meta(key, value) VALUES ('counted_held_since', ?)", (json.dumps(held),))
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()
    # That dashboard froze the install baseline; without the file, each command computes it.
    for frozen in (home / "snap").glob("baseline_state*.json"):
        frozen.unlink()
    return days


# What each command must have kept for "identical" to say anything about it. The
# requests and lean_score memos are the large ones.
USED = {
    "savings": {"request-groups", "baseline_rows", "candidates", "excluded", "coverage", "lean_score"},
    "pilot-report": {"request-groups", "baseline_rows", "candidates", "excluded", "coverage", "lean_score", "walk"},
    "dashboard": {"request-groups", "baseline_rows", "candidates", "excluded", "coverage", "lean_score", "walk",
                  "results", "projects"},
}
COMMANDS = {
    "savings": ("savings", "--json"),
    "pilot-report": ("pilot-report", "--json"),
    "dashboard": ("dashboard", "--user", "--quiet", "--force"),
}


@pytest.fixture(scope="module", params=["claude", "codex"])
def seeded(request, tmp_path_factory):
    base = tmp_path_factory.mktemp("parity")
    home, saved = base / "home", base / "saved"
    home.mkdir()
    days = _seed(home)
    shutil.copytree(home, saved, copy_function=shutil.copy2)
    return request.param, home, saved, days


def _fresh(home, saved):
    shutil.rmtree(home)
    shutil.copytree(saved, home, copy_function=shutil.copy2)


def _outputs(home, saved, runtime, mode, command):
    _fresh(home, saved)
    stdout, result = _run(home, runtime, mode, *COMMANDS[command])
    pages = {p.relative_to(home).as_posix(): p.read_bytes() for p in sorted(home.rglob("dashboard*.html"))}
    conn = sqlite3.connect(home / "snap" / "trends.db")
    rows = {t: conn.execute(f"SELECT * FROM {t} ORDER BY 1").fetchall() for t in ("counted_day_close", "counted_corrections")}
    conn.close()
    return stdout, pages, rows, result


def test_the_seed_holds_every_kind_of_row(seeded):
    runtime, home, saved, days = seeded
    _fresh(home, saved)
    conn = sqlite3.connect(home / "snap" / "trends.db")
    models = " ".join(r[0] or "" for r in conn.execute("SELECT all_model_usage_json FROM session_log"))
    dates = [r[0] for r in conn.execute("SELECT date FROM session_log")]
    conn.close()
    install = INSTALL.strftime("%Y-%m-%d")
    assert CODEX in models
    assert "opus" in models
    assert min(dates) < install < max(dates)
    assert len(days) == 2
    assert list(home.rglob("agent-a1b2c3d4.jsonl"))


@pytest.mark.parametrize("command", sorted(COMMANDS))
def test_output_is_byte_identical_with_the_memo_on_and_off(seeded, command):
    runtime, home, saved, days = seeded
    off = _outputs(home, saved, runtime, "off", command)
    on = _outputs(home, saved, runtime, "on", command)
    again = _outputs(home, saved, runtime, "off", command)
    assert off[3]["kept"] == {}
    if runtime == "claude":
        unused = sorted(USED[command] - set(on[3]["kept"]))
        assert unused == [], "a memo this test is about was never used"
    if command == "dashboard":
        assert off[1], "no dashboard was written"
    else:
        assert json.loads(off[0])
    assert off[:3] == again[:3], "the command is not repeatable, so on and off cannot be compared"
    assert on[0] == off[0]
    assert {k: hashlib.sha256(v).hexdigest() for k, v in on[1].items()} == {
        k: hashlib.sha256(v).hexdigest() for k, v in off[1].items()}
    assert on[2] == off[2]
    if runtime == "claude" and command == "dashboard":
        corrected = [row[1] for row in off[2]["counted_corrections"]]
        stamps = {row[2] for row in off[2]["counted_corrections"]}
        assert corrected == days and len(stamps) == 1
