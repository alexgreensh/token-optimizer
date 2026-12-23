"""Hardly used MCP servers are announced short, decided and counted per person.

Synthetic transcripts only. Every "saves" test has a control beside it that differs in one
fact (no receipt, no short text on record, a text handed over off the record) and must not save.
"""
from __future__ import annotations

from datetime import timedelta
import json
from pathlib import Path
import re
import shutil
import subprocess

import pytest

from test_tool_loading import MODULE, NOW, REPO, reply, write
from test_lever_materialize import measure  # noqa: F401  (fixture: a facade in a temp HOME)

from _measure import lever_materialize, lever_savings, listing_trim, tool_loading  # noqa: E402

FULL = "## garden\nLooks after beds. " + "Water them first. " * 100
SHORT = "## garden\nLooks after beds. (Shortened.)"
BACK = listing_trim.HANDED_OVER + "the garden MCP server's full instructions.\n\n" + FULL


@pytest.fixture()
def facade(measure, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(measure, "QUALITY_CACHE_DIR", tmp_path / ".claude" / "token-optimizer")
    monkeypatch.delenv(listing_trim.SWITCH, raising=False)
    monkeypatch.delenv(tool_loading.SWITCH, raising=False)
    return measure


@pytest.fixture()
def conn(facade):
    connection = facade._init_trends_db()
    lever_savings.ensure_schema(connection)
    listing_trim.ensure_schema(connection)
    connection.commit()
    yield connection
    connection.close()


def announce(text=SHORT, names=("garden",)):
    return {"type": "attachment", "timestamp": NOW.isoformat(),
            "rendered": [{"content": f"<system-reminder>\n{text}\n</system-reminder>"}],
            "attachment": {"type": "mcp_instructions_delta", "addedNames": list(names), "addedBlocks": []}}


def handed(text=BACK):
    return {"type": "attachment", "attachment": {"type": "hook_additional_context", "hookName": "tool.call", "content": [text]}}


def receipt(facade, sid, given=False, **over):
    item = {"key": "garden", "name": "garden", "chars": len(FULL), "short": SHORT, **over}
    folder = Path(facade.QUALITY_CACHE_DIR) / listing_trim.RECEIPT_DIR
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{sid}.json").write_text(json.dumps({
        "v": 1, "session": sid, "policy": "abc123def456", "at": 1, "items": [item],
        "given": [item["key"]] if given else []}), encoding="utf-8")


def turns(count, start=0, cr=20000, **kw):
    """Requests that only read: nothing in them was written to the cache."""
    return [reply(f"m{start + i}", NOW + timedelta(minutes=start + i), cr=cr, **kw) for i in range(count)]


def count(facade, conn, tmp_path, rows, sid="sess-one"):
    with conn:
        return listing_trim.materialize(facade, conn, session_uuid=sid, transcript=write(tmp_path, sid, rows))


# ------------------------------------------------------------------ the rule

@pytest.mark.parametrize("offered, used, held, trims", [
    (9, 0, False, False), (10, 0, False, True), (19, 1, False, False), (20, 1, False, True),
    (20, 2, False, False), (20, 2, True, True), (20, 3, True, False), (9, 0, True, False),
])
def test_rule_at_its_thresholds(offered, used, held, trims):
    rows = [{"offered": ["garden"], "used": ["garden"] if i < used else []} for i in range(offered)]
    assert (listing_trim.decide(rows, ["garden"] if held else []) == ["garden"]) is trims


@pytest.mark.parametrize("row", [
    reply("m0", NOW, calls=[("mcp__my_garden__plant", {})]),
    reply("m0", NOW, calls=[("ToolSearch", {"query": "select:mcp__my_garden__plant"})]),
    {"type": "api-request-shape", "shape": {"tools": [{"name": "mcp__my_garden__plant"}]}},
])
def test_a_call_a_load_and_a_tool_kept_in_front_all_count_as_use(tmp_path, row):
    facts = listing_trim.read_session(write(tmp_path, "sess-use", [announce(names=["my garden"]), row]))
    assert facts["servers"] == facts["used_servers"] == {"my_garden"}


def test_waiting_tools_and_subagents_are_not_use(tmp_path):
    facts = listing_trim.read_session(write(tmp_path, "sess-use", [
        announce(), {"type": "api-request-shape", "shape": {"tools": [{"name": "mcp__garden__plant", "defer_loading": True}]}},
        reply("m0", NOW, calls=[("mcp__garden__plant", {})], isSidechain=True)]))
    assert facts["used_servers"] == set()


# ------------------------------------------------------------------ counting

def test_saves_the_missing_text_on_every_request_at_the_read_price(facade, conn, tmp_path):
    receipt(facade, "sess-one")
    out = count(facade, conn, tmp_path, [announce(), *turns(10)])
    card = lever_savings._card_for(facade, "claude-sonnet-4-6", lever_savings._tier_data(facade), 20010,
                                   as_of=lever_savings._utc_naive(NOW.isoformat()))
    gone = (len(FULL) - len(SHORT)) / listing_trim.CUT_CHARS_PER_TOKEN
    assert out["cost_saved_usd"] == pytest.approx(10 * gone * card["cache_read"] / 1e6, abs=1e-6)
    row = conn.execute("SELECT event_type, cost_saved_usd, detail FROM savings_events").fetchall()
    assert len(row) == 1 and row[0][0] == "listing_trim" and row[0][1] == pytest.approx(out["cost_saved_usd"], abs=1e-6)
    assert json.loads(row[0][2])["servers"] == ["garden"]
    assert count(facade, conn, tmp_path, [announce(), *turns(10)])["inserted"] == 0


def test_no_receipt_saves_nothing(facade, conn, tmp_path):
    assert count(facade, conn, tmp_path, [announce(), *turns(10)])["inserted"] == 0


def test_a_receipt_the_record_does_not_bear_out_saves_nothing(facade, conn, tmp_path):
    receipt(facade, "sess-one")
    assert count(facade, conn, tmp_path, [announce(FULL), *turns(10)])["inserted"] == 0


def test_the_short_text_counts_in_a_recorded_system_prompt_too(facade, conn, tmp_path):
    receipt(facade, "sess-one")
    snapshot = {"type": "attachment", "attachment": {"type": "prompt_snapshot", "systemPrompt": ["You are", f"# Shared\n{SHORT}\n"]}}
    assert count(facade, conn, tmp_path, [announce(""), snapshot, *turns(10)])["cost_saved_usd"] > 0


GONE = (len(FULL) - len(SHORT)) / listing_trim.CUT_CHARS_PER_TOKEN
SENT = {"rendered": [{"content": "listing " * 900}], "type": "attachment",
        "attachment": {"type": "skill_listing", "content": "listing " * 900}}


def paid(*requests):
    """One request each: (cache read, written for an hour)."""
    return [reply(f"m{i}", NOW + timedelta(minutes=i), cr=cr, w1=w1) for i, (cr, w1) in enumerate(requests)]


@pytest.mark.parametrize("requests, writes", [
    ([(15_000, 5_000), (20_000, 100), (20_100, 100)], 1),    # read the system part, wrote the first message
    ([(15_000, 5_000), (20_000, 100), (15_000, 5_300)], 2),  # and wrote it again after a pause
    ([(0, 20_000), (20_000, 100), (20_100, 100)], 1),        # read nothing: wrote everything
    ([(19_000, 1_000), (20_000, 100), (20_100, 100)], 0),    # less unread than the first message holds: unknown
    ([(15_000, 0), (20_000, 100), (20_100, 100)], 0),        # wrote nothing
])
def test_a_request_shown_to_have_written_the_text_counts_at_the_write_price(facade, conn, tmp_path, requests, writes):
    receipt(facade, "sess-one")
    out = count(facade, conn, tmp_path, [announce(), SENT, *paid(*requests)])
    # Sonnet: read $0.30, one-hour write $6 a million.
    assert out["cost_saved_usd"] == pytest.approx(GONE * (writes * 6.0 + (3 - writes) * 0.30) / 1e6, abs=2e-6)


def test_a_text_announced_later_was_written_by_that_request(facade, conn, tmp_path):
    receipt(facade, "sess-one")
    first, *rest = paid((15_000, 5_000), (20_000, 400), (20_400, 100))
    out = count(facade, conn, tmp_path, [SENT, first, announce(), *rest])
    assert out["cost_saved_usd"] == pytest.approx(GONE * (6.0 + 0.30) / 1e6, abs=2e-6)


def test_a_text_in_the_system_prompt_was_written_only_by_a_request_that_read_nothing(facade, conn, tmp_path):
    snapshot = {"type": "attachment", "attachment": {"type": "prompt_snapshot", "systemPrompt": [SHORT]}}
    for sid, read, price in (("sess-one", 15_000, 0.30), ("sess-two", 0, 6.0)):
        receipt(facade, sid)
        out = count(facade, conn, tmp_path, [snapshot, SENT, *paid((read, 20_000 - read))], sid)
        assert out["cost_saved_usd"] == pytest.approx(GONE * price / 1e6, abs=1e-6)


def test_a_text_handed_over_is_charged_as_a_write_again_when_it_is_written_again(facade, conn, tmp_path):
    receipt(facade, "sess-one", given=True)
    first, second, third = paid((15_000, 5_000), (20_000, 1_000), (15_000, 6_500))
    count(facade, conn, tmp_path, [announce(), SENT, first, handed(), second, third])
    detail = json.loads(conn.execute("SELECT detail FROM savings_events").fetchone()[0])
    assert detail["handed_over_usd"] == pytest.approx(len(BACK) / listing_trim.BACK_CHARS_PER_TOKEN * 2 * 6.0 / 1e6, abs=1e-6)


def test_a_text_handed_over_is_charged_and_can_lose(facade, conn, tmp_path):
    receipt(facade, "sess-one", given=True)
    out = count(facade, conn, tmp_path, [announce(), *turns(2), handed(), *turns(8, 2)])
    assert out["inserted"] == 1 and out["cost_saved_usd"] < 0


def test_a_text_handed_over_off_the_record_saves_nothing(facade, conn, tmp_path):
    receipt(facade, "sess-one", given=True)
    assert count(facade, conn, tmp_path, [announce(), *turns(10)])["inserted"] == 0


def test_a_compaction_ends_the_credit_until_the_short_text_is_recorded_again(facade, conn, tmp_path):
    for sid in ("sess-one", "sess-two", "sess-all"):
        receipt(facade, sid)
    ended = count(facade, conn, tmp_path, [announce(), *turns(5), *turns(5, 5, cr=5000)])
    again = count(facade, conn, tmp_path, [announce(), *turns(5), announce(), *turns(5, 5, cr=5000)], "sess-two")
    whole = count(facade, conn, tmp_path, [announce(), *turns(10)], "sess-all")
    assert ended["cost_saved_usd"] == pytest.approx(whole["cost_saved_usd"] / 2, abs=2e-6)
    assert again["cost_saved_usd"] == pytest.approx(whole["cost_saved_usd"], abs=2e-6)


def test_a_broken_transcript_costs_only_this_lever(facade, conn, tmp_path, monkeypatch):
    monkeypatch.setattr(listing_trim, "read_session", lambda path: {}["gone"])
    with conn:
        conn.execute("CREATE TABLE beside (x)")
        assert listing_trim.materialize(facade, conn, session_uuid="sess-one", transcript=tmp_path)["inserted"] == 0
    assert conn.execute("SELECT count(*) FROM beside").fetchone() == (0,)


# ------------------------------------------------------------------ the policy

def history(tmp_path, count=12, used=0):
    for i in range(count):
        calls = [("mcp__garden__plant", {})] if i < used else []
        write(tmp_path, f"sess-h{i:02}", [announce(names=["garden", "kitchen"]),
                                          reply("m0", NOW, calls=[*calls, ("mcp__kitchen__cook", {})])])


def test_the_policy_names_what_was_offered_and_never_used(facade, conn, tmp_path):
    history(tmp_path)
    out = listing_trim.refresh_policy(facade, conn, deadline=float("inf"))
    data = json.loads((Path(facade.QUALITY_CACHE_DIR) / "listing-trim.json").read_text())
    assert (out["servers"], data["known"]) == (["garden"], ["garden", "kitchen"])


def test_a_used_server_is_left_alone(facade, conn, tmp_path):
    history(tmp_path, used=2)
    assert listing_trim.refresh_policy(facade, conn, deadline=float("inf"))["servers"] == []


def test_switched_off_writes_a_policy_that_does_nothing(facade, conn, tmp_path, monkeypatch):
    history(tmp_path)
    monkeypatch.setenv(listing_trim.SWITCH, "0")
    path = Path(facade.QUALITY_CACHE_DIR) / "listing-trim.json"
    assert listing_trim.refresh_policy(facade, conn)["state"] == "ABSENT" and not path.exists()
    monkeypatch.delenv(listing_trim.SWITCH)
    listing_trim.refresh_policy(facade, conn, deadline=float("inf"))
    monkeypatch.setenv(listing_trim.SWITCH, "off")
    listing_trim.refresh_policy(facade, conn)
    data = json.loads(path.read_text())
    assert data["servers"] == data["known"] == []


def test_the_queue_counts_a_session_and_then_writes_the_policy(facade, conn, tmp_path):
    history(tmp_path)
    receipt(facade, "sess-one")
    path = write(tmp_path, "sess-one", [announce(), *turns(10)])
    conn.close()
    lever_materialize.enqueue_session(facade.SNAPSHOT_DIR, session_uuid="sess-one", transcript_path=path, project="")
    stats = lever_materialize.drain_queue(facade)
    assert stats["applied"] == 1
    fresh = facade._init_trends_db()
    try:
        summary = lever_savings.summarize(facade, fresh, "2000-01-01", reconcile=False)["listing_trim"]
    finally:
        fresh.close()
    assert summary["tier"] == "measured" and summary["cost_saved_usd"] > 0 and summary["guides"] == 1
    assert (Path(facade.QUALITY_CACHE_DIR) / "listing-trim.json").exists()


# ------------------------------------------------------------------ both sides agree

def test_both_sides_share_the_words_and_the_files():
    source = (MODULE / "src" / "listing-trim.ts").read_text(encoding="utf-8")
    assert "`" + listing_trim.HANDED_OVER in source
    assert f"'{listing_trim.POLICY_FILE}'" in source and f"'{listing_trim.RECEIPT_DIR}'" in source
    assert int(re.search(r"MAX_NAMES = (\d+)", source).group(1)) == listing_trim.MAX_NAMES


@pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
def test_the_module_reads_this_policy_and_this_module_reads_its_receipt(facade, conn, tmp_path):
    history(tmp_path)
    listing_trim.refresh_policy(facade, conn, deadline=float("inf"))
    folder = Path(facade.QUALITY_CACHE_DIR)
    script = """
      import { emptyTrim, onListing, onUse, parseTrimPolicy, trimReceipt, wanted } from %s
      import { readFileSync } from 'node:fs'
      const policy = parseTrimPolicy(readFileSync(%s, 'utf8'), Date.now() / 1000)
      const cut = onListing(emptyTrim('sess-one'), '# MCP Server Instructions\\n\\n' + %s, policy)
      const used = onUse(cut.trim, wanted('mcp__garden__plant', {}))
      console.log(JSON.stringify([cut.text, trimReceipt(cut.trim, policy.id, 1), used.texts, trimReceipt(used.trim, policy.id, 1)]))
    """ % (json.dumps((MODULE / "src" / "listing-trim.ts").as_uri()), json.dumps(str(folder / "listing-trim.json")), json.dumps(FULL))
    done = subprocess.run(["node", "--experimental-strip-types", "--no-warnings", "--input-type=module", "-e", script],
                          capture_output=True, text=True, timeout=60, cwd=str(REPO))
    if "bad option" in done.stderr:
        pytest.skip("this node cannot read TypeScript")
    assert done.returncode == 0, done.stderr
    text, before, texts, after = json.loads(done.stdout)
    (folder / listing_trim.RECEIPT_DIR).mkdir(parents=True, exist_ok=True)
    path = folder / listing_trim.RECEIPT_DIR / "sess-one.json"
    path.write_text(before, encoding="utf-8")
    assert count(facade, conn, tmp_path, [announce(text), *turns(10)])["cost_saved_usd"] > 0
    path.write_text(after.replace("sess-one", "sess-two"), encoding="utf-8")
    path.rename(path.with_name("sess-two.json"))
    lost = count(facade, conn, tmp_path, [announce(text), handed(texts[0]), *turns(10)], "sess-two")
    assert lost["inserted"] == 1 and lost["cost_saved_usd"] < 0
