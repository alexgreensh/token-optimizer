"""Hardly used built-in tools wait behind ToolSearch, decided and counted per person.

Synthetic transcripts only. Every "saves" test has a control beside it that differs in one
fact (no receipt, schema still on the wire, cold prefix) and must not save.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import contextlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import time

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "skills" / "token-optimizer" / "scripts"))

from _measure import lever_materialize, lever_savings, tool_loading  # noqa: E402
from test_lever_materialize import measure  # noqa: E402,F401  (fixture: a facade in a temp HOME)

MODULE = REPO / "desktop" / "token-optimizer-desktop"
MODEL = "claude-sonnet-4-6"
CORE = ("Bash", "Read", "Edit", "Write", "Skill", "ToolSearch")


def tool(name, chars=3050):
    row = {"name": name, "description": "", "input_schema": {}}
    row["description"] = "d" * (chars - len(json.dumps(row, separators=(",", ":"))))
    return row


def shape(eager, deferred=(), system=("s" * 298, "t" * 298)):
    return {"type": "api-request-shape", "shape": {
        "tools": [tool(n) for n in eager] + [dict(tool(n, 200), defer_loading=True) for n in deferred],
        "system": list(system)}}


def reply(mid, at, *, cr=0, w1=0, fresh=10, out=50, calls=(), model=MODEL, **extra):
    content = [{"type": "tool_use", "id": f"{mid}-{i}", "name": n, "input": a} for i, (n, a) in enumerate(calls)]
    return {"type": "assistant", "timestamp": at.isoformat(), **extra, "message": {
        "id": mid, "model": model, "content": content or [{"type": "text", "text": "ok"}],
        "usage": {"input_tokens": fresh, "output_tokens": out, "cache_read_input_tokens": cr,
                  "cache_creation_input_tokens": w1,
                  "cache_creation": {"ephemeral_1h_input_tokens": w1, "ephemeral_5m_input_tokens": 0}}}}


def write(home, sid, rows):
    path = Path(home) / ".claude" / "projects" / "-tmp-proj" / f"{sid}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return path


def receipt(measure, sid, tools, cut=0):
    folder = Path(measure.QUALITY_CACHE_DIR) / tool_loading.RECEIPT_DIR
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{sid}.json").write_text(json.dumps({
        "v": 1, "session": sid, "policy": "abc123def456", "at": 1,
        "tools": [{"name": n, "description_chars": len(tool(n)["description"])} for n in tools],
        "list_cut_chars": cut}), encoding="utf-8")


@pytest.fixture()
def facade(measure, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(measure, "QUALITY_CACHE_DIR", tmp_path / ".claude" / "token-optimizer")
    monkeypatch.delenv(tool_loading.SWITCH, raising=False)
    return measure


@pytest.fixture()
def conn(facade):
    connection = facade._init_trends_db()
    lever_savings.ensure_schema(connection)
    tool_loading.ensure_schema(connection)
    connection.commit()
    yield connection
    connection.close()


NOW = datetime.now(timezone.utc).replace(microsecond=0)


# ------------------------------------------------------------------ the rule

def sessions(carried, used, name="Workflow"):
    return [{"carried": [name], "used": [name] if i < used else []} for i in range(carried)]


@pytest.mark.parametrize("carried, used, held, moves", [
    (9, 0, False, False), (10, 0, False, True),       # never used: ten sessions say so
    (19, 1, False, False), (20, 1, False, True),      # hardly used: twenty sessions say so
    (20, 2, False, False), (20, 2, True, True),       # between the two thresholds the last answer stands
    (20, 3, True, False), (9, 0, True, False),        # used again, or evidence aged out: back in front
])
def test_rule_at_its_thresholds(carried, used, held, moves):
    assert (tool_loading.decide(sessions(carried, used), ["Workflow"] if held else []) == ["Workflow"]) is moves


@pytest.mark.parametrize("name", sorted(tool_loading.KEEP) + ["mcp__mail__send", "bad name", "*"])
def test_rule_never_moves_core_tools_or_tools_the_person_put_in_front(name):
    assert tool_loading.decide(sessions(50, 0, name)) == []


def test_both_sides_keep_the_same_tools_in_front():
    source = (MODULE / "src" / "tool-loading.ts").read_text(encoding="utf-8")
    listed = re.search(r"KEEP: ReadonlySet<string> = new Set\(\[([^\]]*)\]\)", source).group(1)
    assert set(re.findall(r"'([^']+)'", listed)) == set(tool_loading.KEEP)
    assert f"POLICY_FILE = '{tool_loading.POLICY_FILE}'" in source
    assert f"RECEIPT_DIR = '{tool_loading.RECEIPT_DIR}'" in source


# ------------------------------------------------------------------ reading one transcript

def test_transcript_facts(tmp_path):
    path = write(tmp_path, "s1", [
        shape(["Read"]),  # a side request's short list is not the session's
        shape([*CORE, "Workflow"]),
        reply("m1", NOW, w1=100), reply("m1", NOW, w1=100, calls=[("Bash", {})]),  # one reply, streamed twice
        reply("x", NOW, calls=[("Workflow", {})], isSidechain=True),
        shape(CORE, ["Workflow"]),
        reply("m2", NOW, cr=100, calls=[("ToolSearch", {"query": "select:Workflow"})]),
        reply("m3", NOW, model="<synthetic>"),
    ])
    facts = tool_loading.read_session(path)
    assert set(facts["front"]) == {*CORE, "Workflow"} and facts["front"]["Workflow"][0] == 3050
    assert ["Workflow" in r["sent"]["eager"] for r in facts["requests"]] == [True, False]
    assert facts["used"] == {"Bash": 1, "ToolSearch": 1}
    assert facts["loads"] == [(0, "Bash"), (1, "select:Workflow")]


# ------------------------------------------------------------------ counting

PREFIX = 6 * 1000 + 2 * 300 / 3.0  # six 3,050-char tools at 3.05, two 300-char system parts at 3.0


def warm_session(home, sid, *, eager=CORE, requests=10, first=None, calls=None):
    rows = [shape(eager, ["Workflow"])]
    for i in range(requests):
        kind = dict(cr=20_000) if (i or not first) else first
        rows.append(reply(f"m{i}", NOW + timedelta(seconds=i), calls=(calls or {}).get(i, ()), **kind))
    return write(home, sid, rows)


def count(facade, conn, path, *, seen_before=True):
    if seen_before:  # an earlier session of this person's carried the schema: its real wire size is known
        tool_loading.remember(conn, "earlier", {"front": {"Workflow": [3050, len(tool("Workflow")["description"])]},
                                                "started": 1.0, "used": {}}, {})
    out = tool_loading.materialize(facade, conn, session_uuid=path.stem, transcript=path)
    conn.commit()
    row = conn.execute("SELECT cost_saved_usd, tokens_saved, detail FROM savings_events WHERE event_type = ?",
                       (tool_loading.EVENT,)).fetchone()
    return out, row and (row[0], row[1], json.loads(row[2]))


def test_a_warm_session_saves_the_schema_at_the_cache_read_price_less_the_name(facade, conn, tmp_path):
    receipt(facade, "s1", ["Workflow"])
    out, (usd, tokens, detail) = count(facade, conn, warm_session(tmp_path, "s1"))
    name = 110 / 2.4
    # Sonnet: read $0.30, one-hour write $6 a million. A 1,000-token schema gone from ten requests.
    expected = (10 * 1000 * 0.30 - 10 * name * 0.30 - name * (6.0 - 0.30)) / 1e6
    assert usd == pytest.approx(expected, abs=2e-6)
    assert tokens == 10 * int(1000 - name) and out["inserted"] == 1
    assert detail["tier"] == "measured" and detail["tools"] == ["Workflow"] and detail["cold_requests"] == 0


def test_no_receipt_no_saving(facade, conn, tmp_path):
    """Claude Code may defer a tool itself: gone from the wire, but not our doing."""
    out, row = count(facade, conn, warm_session(tmp_path, "s1"))
    assert row is None and out["inserted"] == 0


def test_receipt_but_schema_still_on_the_wire_is_no_saving(facade, conn, tmp_path):
    """Tool search switched off by the person: the module's answer is ignored by Claude Code."""
    receipt(facade, "s1", ["Workflow"])
    _, row = count(facade, conn, warm_session(tmp_path, "s1", eager=[*CORE, "Workflow"]))
    assert row is None


def test_a_cold_tool_list_is_charged_in_full(facade, conn, tmp_path):
    receipt(facade, "s1", ["Workflow"])
    _, (usd, _, detail) = count(facade, conn, warm_session(tmp_path, "s1", first=dict(cr=0, w1=20_000)))
    assert detail["cold_requests"] == 1
    assert detail["cold_usd"] == pytest.approx(PREFIX * (6.0 - 0.30) / 1e6, abs=1e-6)
    assert usd < 0  # ten short requests do not earn a cold start back, and the row says so


def priced(facade, conn, home, requests, *, models=(), calls=None, eager=None):
    rows = []
    for i, (cr, w1) in enumerate(requests):
        if not i or (eager and i in eager):
            rows.append(shape((eager or {}).get(i, CORE), ["Workflow"]))
        rows.append(reply(f"m{i}", NOW + timedelta(minutes=i), cr=cr, w1=w1, calls=(calls or {}).get(i, ()),
                          model=dict(enumerate(models)).get(i, MODEL)))
    receipt(facade, "s1", ["Workflow"])
    return count(facade, conn, write(home, "s1", rows))[1][2]


def test_a_list_that_expired_in_the_session_would_have_been_written_whole(facade, conn, tmp_path):
    """The request before had the same list, so the stock list had expired as well: no charge, and a write saved."""
    detail = priced(facade, conn, tmp_path, [(20_000, 100), (20_100, 100), (0, 20_300), (20_300, 100)])
    assert detail["credit_usd"] == pytest.approx(1000 * (3 * 0.30 + 6.0) / 1e6, abs=1e-6)
    assert detail["written_usd"] == pytest.approx(1000 * (6.0 - 0.30) / 1e6, abs=1e-6)
    assert detail["cold_requests"] == 0 and detail["cold_usd"] == 0


@pytest.mark.parametrize("change", [
    {"requests": [(0, 20_300), (20_300, 100)]},                                        # the session's first request
    {"models": (MODEL, "claude-opus-4-6")},                                            # another model has its own cache
    {"eager": {0: CORE, 1: (*CORE, "Glob")}},                                          # the list itself changed
])
def test_a_cold_list_that_may_have_been_warm_without_us_stays_charged(facade, conn, tmp_path, change):
    detail = priced(facade, conn, tmp_path, **{"requests": [(20_000, 100), (0, 20_300)], **change})
    assert not detail.get("written_usd") and detail["cold_requests"] == 1 and detail["cold_usd"] > 0


def test_a_loaded_tool_is_charged_as_a_write_again_when_it_is_written_again(facade, conn, tmp_path):
    calls = {0: [("ToolSearch", {"query": "select:Workflow"})]}
    warm = [(20_000, 100), (20_100, 1_100), (21_200, 100)]
    before = priced(facade, conn, tmp_path / "a", warm, calls=calls)["detour_usd"]
    conn.execute("DELETE FROM savings_events")
    after = priced(facade, conn, tmp_path / "b", [*warm[:2], (7_000, 14_300)], calls=calls)["detour_usd"]
    assert after - before == pytest.approx(1000 * (6.0 - 0.30) / 1e6, abs=2e-6)


def test_the_charge_for_a_loaded_tool_ends_at_a_compaction(facade, conn, tmp_path):
    """Loaded at 100,000 tokens, three requests later the context is summarized: ten more requests carry nothing."""
    load = [("ToolSearch", {"query": "select:Workflow"})]
    requests = [(100_000, 0)] * 4 + [(20_000, 0)] * 10
    once = priced(facade, conn, tmp_path / "a", requests, calls={0: load})["detour_usd"]
    trip = lambda prompt: (prompt + 10) * 0.30 + 180 * 6.0 + 120 * 15.0  # noqa: E731
    assert once == pytest.approx((trip(100_000) + 1000 * (6.0 + 3 * 0.30)) / 1e6, abs=2e-6)
    conn.execute("DELETE FROM savings_events")
    twice = priced(facade, conn, tmp_path / "b", requests, calls={0: load, 5: load})["detour_usd"]
    assert twice - once == pytest.approx((trip(20_000) + 1000 * (6.0 + 8 * 0.30)) / 1e6, abs=2e-6)


@pytest.mark.parametrize("requests, writes", [
    ([(15_000, 5_000), (20_000, 100), (15_000, 5_300)], 2), ([(19_990, 10), (20_000, 100), (20_100, 100)], 0)])
def test_a_shorter_list_counts_at_the_write_price_where_it_was_written(facade, conn, tmp_path, requests, writes):
    receipt(facade, "s1", [], CUT)
    path = write(tmp_path, "s1", [shape(CORE), listed()] + [
        reply(f"m{i}", NOW, cr=cr, w1=w1) for i, (cr, w1) in enumerate(requests)])
    _, row = count(facade, conn, path, seen_before=False)
    assert row[0] == pytest.approx(CUT / 2.4 * (writes * 6.0 + (3 - writes) * 0.30) / 1e6, abs=2e-6)


def test_a_tool_loaded_later_pays_its_round_trip_once(facade, conn, tmp_path):
    receipt(facade, "s1", ["Workflow"])
    calls = {3: [("ToolSearch", {"query": "select:Workflow"})], 4: [("Workflow", {})]}
    _, (_, _, detail) = count(facade, conn, warm_session(tmp_path, "s1", calls=calls))
    assert detail["tools_loaded_later"] == ["Workflow"]
    trip = 20_010 * 0.30 + 180 * 6.0 + 120 * 15.0
    carry = 1000 * (6.0 + 0.30 * 6)
    assert detail["detour_usd"] == pytest.approx((trip + carry) / 1e6, abs=1e-6)


def test_an_unseen_schema_counts_its_description_only(facade, conn, tmp_path):
    receipt(facade, "s1", ["Workflow"])
    _, (_, _, detail) = count(facade, conn, warm_session(tmp_path, "s1"), seen_before=False)
    assert detail["tokens_per_request"] == int(len(tool("Workflow")["description"]) / 3.05)


NAMES = ["mcp__crm__get", "mcp__crm__list", "mcp__crm__add", "mcp__mail__send", "WebSearch", "mcp__crm__odd: hint"]
CUT = 2 * len("mcp__crm__") - 2


def listed(names=NAMES, **extra):
    return {"type": "attachment", "attachment": {"type": "deferred_tools_delta", "addedNames": names, "addedLines": names}, **extra}


@pytest.mark.parametrize("cut, credited", [(CUT, CUT), (7, 7), (10_000, CUT), (0, None)])
def test_a_shorter_list_is_credited_up_to_what_both_records_say(facade, conn, tmp_path, cut, credited):
    receipt(facade, "s1", [], cut)
    path = write(tmp_path, "s1", [shape(CORE), listed(), listed(isSidechain=True)] + [
        reply(f"m{i}", NOW, cr=size) for i, size in enumerate((20_000, 30_000, 5_000, 6_000))])
    _, row = count(facade, conn, path, seen_before=False)
    if credited is None:
        assert row is None
    else:  # two requests; the third is a compaction whose new list is not in the record, so nothing more
        assert row[2]["shorter_list_usd"] == row[0] == pytest.approx(2 * credited / 2.4 * 0.30 / 1e6, abs=1e-6)


@pytest.mark.parametrize("sent, credited", [("mcp__mail__{read,send}", True), ("mcp__mail__read\nmcp__mail__send", False)])
def test_a_shorter_list_needs_the_text_that_was_sent(sent, credited):
    row = listed(rendered=[{"type": "text", "text": sent}])
    cut = tool_loading.list_cut(["mcp__mail__read", "mcp__mail__send"], row["rendered"])
    assert cut == (len("mcp__mail__read\nmcp__mail__send") - len(sent) if credited else 0)


def test_a_list_another_plugin_put_back_is_not_credited(facade, conn, tmp_path):
    receipt(facade, "s1", [], CUT)
    path = write(tmp_path, "s1", [shape(CORE), listed(rendered=["\n".join(NAMES)]), reply("m0", NOW, cr=30_000)])
    assert count(facade, conn, path, seen_before=False)[1] is None


def test_a_list_sent_again_after_a_compaction_is_credited_again(facade, conn, tmp_path):
    receipt(facade, "s1", [], CUT)
    path = write(tmp_path, "s1", [shape(CORE), listed(), reply("m0", NOW, cr=30_000), listed(), reply("m1", NOW, cr=5_000)])
    _, row = count(facade, conn, path, seen_before=False)
    assert row[0] == pytest.approx(2 * CUT / 2.4 * 0.30 / 1e6, abs=1e-6)


def test_counting_twice_adds_nothing(facade, conn, tmp_path):
    receipt(facade, "s1", ["Workflow"])
    path = warm_session(tmp_path, "s1")
    count(facade, conn, path)
    out, _ = count(facade, conn, path)
    assert out["inserted"] == 0
    assert conn.execute("SELECT COUNT(*) FROM savings_events").fetchone() == (1,)


@pytest.mark.parametrize("sid", ["../../etc/passwd", "", "a/b"])
def test_a_session_id_is_never_a_path(facade, sid):
    assert tool_loading.read_receipt(Path(facade.QUALITY_CACHE_DIR), sid) == ({}, 0)


# ------------------------------------------------------------------ the policy file

def seed(home, n=12, *, used=0, days=1):
    for i in range(n):
        at = NOW - timedelta(days=days, minutes=i)
        write(home, f"p{i}", [shape([*CORE, "Workflow", "Agent"]),
                              reply("m1", at, w1=100, calls=[("Agent", {})] + ([("Workflow", {})] if i < used else []))])


def policy(facade):
    return Path(facade.QUALITY_CACHE_DIR) / tool_loading.POLICY_FILE


def refresh(facade, conn, now=None):
    return tool_loading.refresh_policy(facade, conn, deadline=time.monotonic() + 30, now=now)


def test_policy_comes_from_past_transcripts_and_keeps_its_bytes(facade, conn, tmp_path):
    seed(tmp_path)
    assert refresh(facade, conn) == {"state": "FRESH", "tools": ["Workflow"]}
    before = policy(facade).read_bytes(), policy(facade).stat().st_mtime_ns
    refresh(facade, conn)
    assert (policy(facade).read_bytes(), policy(facade).stat().st_mtime_ns) == before
    assert json.loads(before[0])["tools"] == ["Workflow"]
    refresh(facade, conn, now=time.time() + 8 * 86400)  # a week on: same tools, a new date
    assert json.loads(policy(facade).read_text())["built_at"] > json.loads(before[0])["built_at"]


def test_too_little_evidence_moves_nothing_but_still_groups_names(facade, conn, tmp_path):
    seed(tmp_path, 9)
    assert refresh(facade, conn) == {"state": "FRESH", "tools": []}
    data = json.loads(policy(facade).read_text())
    assert data["tools"] == [] and data["group"] is True


def test_a_tool_used_again_comes_back_in_front(facade, conn, tmp_path):
    seed(tmp_path)
    refresh(facade, conn)
    conn.execute("UPDATE tool_loading_sessions SET used = '[\"Workflow\"]' WHERE session_uuid IN ('p0', 'p1')")
    conn.commit()
    assert refresh(facade, conn)["tools"] == []
    assert json.loads(policy(facade).read_text())["tools"] == []


def test_a_session_whose_tool_we_moved_still_counts_as_carrying_it(facade, conn, tmp_path):
    receipt(facade, "s1", ["Workflow"])
    tool_loading.materialize(facade, conn, session_uuid="s1", transcript=warm_session(tmp_path, "s1"))
    assert "Workflow" in json.loads(conn.execute("SELECT carried FROM tool_loading_sessions").fetchone()[0])


def test_the_switch_empties_the_policy_and_never_creates_one(facade, conn, tmp_path, monkeypatch):
    seed(tmp_path)
    monkeypatch.setenv(tool_loading.SWITCH, "0")
    assert refresh(facade, conn)["state"] == "ABSENT" and not policy(facade).exists()
    monkeypatch.delenv(tool_loading.SWITCH)
    refresh(facade, conn)
    monkeypatch.setenv(tool_loading.SWITCH, "off")
    refresh(facade, conn)
    data = json.loads(policy(facade).read_text())
    assert data["tools"] == [] and data["group"] is False


def test_another_runtime_gets_no_policy(facade, conn, tmp_path, monkeypatch):
    seed(tmp_path)
    monkeypatch.setattr(facade, "detect_runtime", lambda: "codex")
    assert refresh(facade, conn)["state"] == "ABSENT" and not policy(facade).exists()


def test_a_crash_while_publishing_leaves_the_old_policy_whole(facade, conn, tmp_path, monkeypatch):
    seed(tmp_path)
    refresh(facade, conn)
    before = policy(facade).read_bytes()
    conn.execute("UPDATE tool_loading_sessions SET used = '[\"Agent\", \"Workflow\"]'")
    conn.commit()
    with monkeypatch.context() as m:
        m.setattr(lever_materialize.os, "replace", lambda a, b: (_ for _ in ()).throw(OSError("simulated crash")))
        assert tool_loading.after_drain(facade, conn)["state"] == "ERROR"
    assert policy(facade).read_bytes() == before
    assert [p.name for p in policy(facade).parent.glob("*.writing")] == []
    assert tool_loading.after_drain(facade, conn) == {"state": "FRESH", "tools": []}


def test_every_transcript_is_read_once(facade, conn, tmp_path, monkeypatch):
    seed(tmp_path, 3)
    write(tmp_path, "empty", [{"type": "user"}])
    reads = []
    real = tool_loading.read_session
    monkeypatch.setattr(tool_loading, "read_session", lambda p: (reads.append(p.stem), real(p))[1])
    refresh(facade, conn)
    refresh(facade, conn)
    assert sorted(reads) == ["empty", "p0", "p1", "p2"]


def test_an_expired_deadline_reads_nothing_and_the_next_run_catches_up(facade, conn, tmp_path):
    seed(tmp_path)
    facade._last_jsonl_scan_incomplete = True  # another reader's flag survives our scan
    late = tool_loading.refresh_policy(facade, conn, deadline=time.monotonic() - 1)
    assert late["tools"] == [] and facade._last_jsonl_scan_incomplete is True
    assert refresh(facade, conn)["tools"] == ["Workflow"]


# ------------------------------------------------------------------ end to end

def drain(facade, path):
    lever_materialize.enqueue_session(facade.SNAPSHOT_DIR, session_uuid=path.stem, transcript_path=path, project="")
    return lever_materialize.drain_queue(facade)


def node(script):
    """The JSON the hooks module's own code prints."""
    exe = shutil.which("node")
    if not exe:
        pytest.skip("node is not installed")
    done = subprocess.run([exe, "--experimental-strip-types", "--no-warnings", "--input-type=module", "-e", script],
                          capture_output=True, text=True, timeout=60)
    if done.returncode and "bad option" in done.stderr:
        pytest.skip("this node cannot strip types")
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def test_session_end_writes_a_policy_the_hooks_module_accepts(facade, tmp_path):
    seed(tmp_path)
    assert drain(facade, tmp_path / ".claude/projects/-tmp-proj/p0.jsonl")["applied"] == 1
    names = node(f"import {{ parsePolicy }} from {json.dumps((MODULE / 'src/tool-loading.ts').as_uri())}\n"
                 f"import {{ readFileSync }} from 'node:fs'\n"
                 f"const p = parsePolicy(readFileSync({json.dumps(str(policy(facade)))}, 'utf8'), Date.now() / 1000)\n"
                 "console.log(JSON.stringify([[...p.tools], p.group]))")
    assert names == [["Workflow"], True]


def test_the_counted_cut_is_the_cut_the_module_makes():
    out = node(f"import {{ groupNames }} from {json.dumps((MODULE / 'src/tool-loading.ts').as_uri())}\n"
               f"const t = 'deferred tools are now available via ToolSearch\\n' + {json.dumps(chr(10).join(NAMES))}\n"
               "console.log(t.length - groupNames(t).length)")
    assert out == tool_loading.list_cut(NAMES) == CUT


def test_the_saving_reaches_the_dashboard_line_the_total_and_the_pilot_line(facade, tmp_path):
    receipt(facade, "s1", ["Workflow"])
    path = warm_session(tmp_path, "s1", requests=40)
    empty = facade._get_savings_summary(days=30)
    assert drain(facade, path)["applied"] == 1
    summary = facade._get_savings_summary(days=30)
    lever = summary["lever_savings"]["tool_loading"]
    assert lever["status"] == "ok" and lever["tier"] == "measured" and lever["tools"] == ["Workflow"]
    assert lever["cost_saved_usd"] > 0
    assert summary["total_cost_usd"] - empty["total_cost_usd"] == pytest.approx(lever["cost_saved_usd"], abs=1e-3)
    assert empty["lever_savings"]["tool_loading"]["display_value"] == lever_savings.NOT_MEASURED
    lines = [lever_savings.format_pilot_line(x) for x in lever_savings.pilot_levers(summary)]
    assert [x for x in lines if x.startswith("Tools on demand: $") and x.endswith("[measured]")]


# ------------------------------------------------------------------ subagents and forks

def subagent(home, sid, name="agent-a1", *, waiting=("Workflow",), eager=("Read", "ToolSearch"), requests=30, ids="r"):
    """A subagent's own transcript, as Claude Code writes it: replies on a side chain, a short tool list."""
    path = Path(home) / ".claude" / "projects" / "-tmp-proj" / sid / "subagents" / f"{name}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [shape(eager, ["DeferredToolPlaceholder"])]
    if waiting:
        rows.append({"type": "attachment", "isSidechain": True, "attachment": {
            "type": "deferred_tools_delta", "addedNames": list(waiting)}})
    rows += [reply(f"{name}-{i}", NOW + timedelta(seconds=i), cr=20_000, isSidechain=True, requestId=f"{ids}{i}")
             for i in range(requests)]
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return path


def rows_of(facade):
    with contextlib.closing(facade._init_trends_db()) as db:
        return {sid: (usd, json.loads(detail)) for sid, usd, detail in db.execute(
            "SELECT session_uuid, cost_saved_usd, detail FROM savings_events WHERE event_type = ?", (tool_loading.EVENT,))}


def test_a_subagent_is_counted_under_its_parents_receipt(facade, tmp_path):
    receipt(facade, "s1", ["Workflow", "Artifact"])
    path = warm_session(tmp_path, "s1")
    subagent(tmp_path, "s1")
    assert drain(facade, path)["applied"] == 1
    rows = rows_of(facade)
    assert set(rows) == {"s1", "s1:sub:agent-a1"}
    usd, detail = rows["s1:sub:agent-a1"]
    assert usd > 0 and detail["subagent"] and detail["tools"] == ["Workflow"] and detail["requests"] == 30
    assert not rows["s1"][1]["subagent"]
    with contextlib.closing(facade._init_trends_db()) as db:  # no evidence for the policy
        assert [r[0] for r in db.execute("SELECT session_uuid FROM tool_loading_sessions WHERE session_uuid LIKE 's1%'")] == ["s1"]


@pytest.mark.parametrize("told, waiting, eager", [
    ([], ("Workflow",), ("Read", "ToolSearch")),                       # nothing was moved in this process
    (["Workflow"], (), ("Read",)),                                     # this kind of agent never had the tool
    (["Workflow"], ("WebFetch",), ("Read", "ToolSearch")),             # others wait, this one it never had
    (["Workflow"], ("Workflow",), ("Read", "ToolSearch", "Workflow")),  # its schema was sent after all
])
def test_a_subagent_without_both_halves_earns_nothing(facade, tmp_path, told, waiting, eager):
    if told:
        receipt(facade, "s1", told)
    path = warm_session(tmp_path, "s1")
    subagent(tmp_path, "s1", waiting=waiting, eager=eager)
    drain(facade, path)
    assert "s1:sub:agent-a1" not in rows_of(facade)


def test_requests_a_fork_copied_from_its_parent_are_counted_once(facade, tmp_path):
    receipt(facade, "s1", ["Workflow"])
    path = write(tmp_path, "s1", [shape(CORE, ["Workflow"])] + [
        reply(f"m{i}", NOW + timedelta(seconds=i), cr=20_000, requestId=f"r{i}") for i in range(10)])
    subagent(tmp_path, "s1", requests=30)  # its first ten request ids are the parent's
    drain(facade, path)
    rows = rows_of(facade)
    assert (rows["s1"][1]["requests"], rows["s1:sub:agent-a1"][1]["requests"]) == (10, 20)
    receipt(facade, "s2", ["Workflow"])    # and a main session forked from it, two requests longer
    copy = write(tmp_path, "s2", [shape(CORE, ["Workflow"])] + [
        reply(f"m{i}", NOW + timedelta(seconds=i), cr=20_000, requestId=f"{'r' if i < 10 else 'new'}{i}") for i in range(12)])
    drain(facade, copy)
    assert rows_of(facade)["s2"][1]["requests"] == 2


def test_the_dashboard_keeps_naming_every_moved_tool_after_a_subagent(facade, tmp_path):
    receipt(facade, "s1", ["ListAgents", "Workflow"])
    path = warm_session(tmp_path, "s1", requests=40)
    subagent(tmp_path, "s1")
    drain(facade, path)
    lever = facade._get_savings_summary(days=30)["lever_savings"]["tool_loading"]
    assert lever["tools"] == ["ListAgents", "Workflow"]
    assert lever["cost_saved_usd"] == pytest.approx(sum(usd for usd, _ in rows_of(facade).values()), abs=1e-3)


@pytest.mark.parametrize("step, error", [("refresh_policy", sqlite3.OperationalError), ("record_session", TypeError)])
def test_a_failure_here_never_blocks_the_other_levers(facade, tmp_path, monkeypatch, step, error):
    path = warm_session(tmp_path, "s1")
    monkeypatch.setattr(tool_loading, step, lambda *a, **k: (_ for _ in ()).throw(error("x")))
    assert drain(facade, path)["applied"] == 1
