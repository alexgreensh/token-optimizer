"""A shorter agent list also saves in the subagents whose own transcript shows that list."""
import json
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/token-optimizer/scripts"))
from test_structural_ledger import HOME, LOCAL, _db, _mods, _session, _trim, m  # noqa: E402,F401
from _measure import setup_step, structural_report  # noqa: E402

OPUS56 = {"input": 4.0, "cache_write": 5.0, "cache_write_1h": 8.0, "cache_read": 0.2, "output": 20.0}
DAY = datetime.now().replace(hour=12, minute=0, second=0, microsecond=0) - timedelta(days=1)
LIST = {"type": "agent_listing_delta", "addedTypes": ["general-purpose", "Explore"], "addedLines": ["x" * 2000, "y" * 2000],
        "removedTypes": [], "isInitial": True}
SMALL = {"type": "system", "subtype": "compact_boundary"}


def _file(folder, name, steps, at=DAY, session="parent", run=False):
    """A subagent transcript: an int pair is a request (read, written), anything else a record as it stands."""
    path, n = folder / "projects" / "p" / session / "subagents" / ("agent-%s.jsonl" % name), 0
    path = folder / "projects" / "p" / (name + ".jsonl") if run else path
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as out:
        for i, step in enumerate(steps):
            row = {"timestamp": (at + timedelta(seconds=i)).astimezone().isoformat(), "isSidechain": not run}
            if isinstance(step, tuple):
                n += 1
                row.update(type="assistant", requestId="%s-%d" % (name, n), message={
                    "id": "m%s%d" % (name, n), "model": "claude-opus-5-6", "usage": {
                        "cache_read_input_tokens": step[0], "cache_creation_input_tokens": step[1], "input_tokens": 0}})
            elif step.get("type") == "agent_listing_delta":
                row.update(type="attachment", attachment=step)
            else:
                row.update(step)
            out.write(json.dumps(row) + "\n")
    old = DAY.timestamp()
    os.utime(path, (old, old))
    return path


def _bill(conn, m, path, owner, calls=1, model="claude-opus-5-6"):
    for line in path.read_text(encoding="utf-8").splitlines():
        row = json.loads(line)
        if row["type"] == "assistant":
            key = m._request_base_key(m._usage_request_key(row, row["message"]))
            conn.execute("INSERT INTO usage_request_claims (request_hash, owner_hash, calls, model, day) VALUES (?,?,?,?,?)",
                         (m._stable_hash63(key), m._stable_hash63(owner), calls, model, DAY.strftime("%Y-%m-%d")))


def _setup(m, tmp_path, files, billed=True, item="old-agent", tokens=1000, closed=None):
    """The page's row for one agent trim of tokens, proven by a step that main sessions carried 10 times."""
    L = _mods()[0]
    conn = _db(m)
    for name, steps in files.items():
        path = _file(tmp_path, name, steps)
        if billed:
            _bill(conn, m, path, "parent")
    _session(conn, m, "parent", LOCAL, DAY, path=str(tmp_path / "projects" / "p" / "parent.jsonl"))
    conn.commit()
    conn.close()
    when = DAY - timedelta(hours=2)
    trims = L.load_trims_from([_trim(L, when.astimezone().isoformat(), tokens=tokens, comp="agents", item=item)])
    trims[0].update(tier="estimated", closed_at=closed.astimezone().isoformat() if closed else None)
    return trims


def _row(m, monkeypatch, trims, days=3):
    step = {"share": 1.0, "drop": trims[0]["tokens"], "size": trims[0]["tokens"],
            "carried": [(DAY.timestamp(), 10, 2e-7, {}, ())]}
    monkeypatch.setattr(setup_step, "measured_epochs", lambda *a, **k: {trims[0]["ts_epoch"]: step})
    monkeypatch.setattr(m, "_counted_exact_card", lambda *a, **k: OPUS56)
    out = structural_report.compute(days=days, f=m, home=HOME, trims=[dict(t) for t in trims])
    assert out["status"] == "ok", out
    return out["trims"][0]


MAIN = 10 * 1000 * 0.2 / 1e6


def test_a_subagent_pays_the_list_once_and_reads_it_until_a_rebuild(m, tmp_path, monkeypatch):
    # request 1 has no list yet, 2 writes it, 3 reads it, 4 rebuilds the context below it, 5 reads it
    row = _row(m, monkeypatch, _setup(m, tmp_path, {"s": [
        (15_000, 5_000), LIST, (20_000, 2_000), (22_000, 500), (15_000, 9_000), (24_000, 500)]}))
    assert (row["requests"], row["subagent_requests"]) == (14, 4)
    assert (row["read_tokens"], row["write_tokens"]) == (12_000, 2_000)
    assert row["cost_saved_usd"] == pytest.approx(MAIN + 2 * 1000 * 5.0 / 1e6 + 2 * 1000 * 0.2 / 1e6)


def test_a_subagent_that_never_got_a_list_saves_nothing(m, tmp_path, monkeypatch):
    row = _row(m, monkeypatch, _setup(m, tmp_path, {"s": [(0, 20_000), (20_000, 900)]}))
    assert (row["requests"], row["subagent_requests"]) == (10, 0) and row["cost_saved_usd"] == pytest.approx(MAIN)


def test_a_compaction_ends_the_list_until_it_is_announced_again(m, tmp_path, monkeypatch):
    row = _row(m, monkeypatch, _setup(m, tmp_path, {"s": [
        (0, 20_000), LIST, (20_000, 2_000), SMALL, (15_000, 9_000), (24_000, 500), LIST, (24_500, 1_500), (26_000, 300)]}))
    assert (row["subagent_requests"], row["write_tokens"]) == (3, 2_000)


def test_a_list_that_still_names_the_trimmed_agent_saves_nothing(m, tmp_path, monkeypatch):
    steps = {"s": [(0, 20_000), LIST, (20_000, 2_000)]}
    assert _row(m, monkeypatch, _setup(m, tmp_path, steps, item="Explore"))["subagent_requests"] == 0


def test_a_list_of_only_built_in_agents_saves_nothing_beside_one_with_own_agents(m, tmp_path, monkeypatch):
    def note(*own):
        return {**LIST, "addedTypes": ["Explore", *own], "builtInTypes": ["Explore"]}
    bare, full = [(0, 20_000), note(), (20_000, 2_000)], [(0, 20_000), note("mine"), (20_000, 2_000), (22_000, 500)]
    assert _row(m, monkeypatch, _setup(m, tmp_path, {"a": bare, "b": full}))["subagent_requests"] == 2


def test_the_last_own_agent_trimmed_still_saves(m, tmp_path, monkeypatch):
    note = {**LIST, "builtInTypes": LIST["addedTypes"]}
    assert _row(m, monkeypatch, _setup(m, tmp_path, {"s": [(0, 20_000), note, (20_000, 2_000)]}))["subagent_requests"] == 1


def test_a_later_note_of_one_agent_is_not_a_new_list(m, tmp_path, monkeypatch):
    one = {**LIST, "addedTypes": ["late"], "addedLines": ["z" * 40], "isInitial": False}
    row = _row(m, monkeypatch, _setup(m, tmp_path, {"s": [(0, 20_000), LIST, (20_000, 2_000), one, (22_000, 900)]}))
    assert (row["subagent_requests"], row["write_tokens"]) == (2, 1_000)


FILE = "projects/p/parent/subagents/agent-s.jsonl"


@pytest.mark.parametrize("calls,mine", [(1, 0), (0, 1)])
def test_a_request_another_main_session_holds_too_is_not_counted(m, tmp_path, monkeypatch, calls, mine):
    trims = _setup(m, tmp_path, {"s": [(0, 20_000), LIST, (20_000, 2_000), (22_000, 500)]}, billed=False)
    conn = m._init_trends_db()
    _session(conn, m, "main", LOCAL, DAY)
    _bill(conn, m, tmp_path / FILE, "main", calls=calls)
    _bill(conn, m, tmp_path / FILE, "parent", calls=mine)
    conn.commit()
    conn.close()
    assert _row(m, monkeypatch, trims)["subagent_requests"] == 0


def test_a_request_without_a_bill_or_without_a_known_price_is_not_counted(m, tmp_path, monkeypatch):
    trims = _setup(m, tmp_path, {"s": [(0, 20_000), LIST, (20_000, 2_000)]}, billed=False)
    assert _row(m, monkeypatch, trims)["subagent_requests"] == 0
    conn = m._init_trends_db()
    _bill(conn, m, tmp_path / FILE, "parent", model=None)  # the transcript names a model, the bill does not
    conn.commit()
    conn.close()
    assert _row(m, monkeypatch, trims)["subagent_requests"] == 0


def test_the_first_request_of_a_subagent_never_counts(m, tmp_path, monkeypatch):
    # it can be the session's own request, copied in, and that one is in the session's calls
    row = _row(m, monkeypatch, _setup(m, tmp_path, {"s": [LIST, (0, 20_000), (20_000, 500)]}))
    assert row["subagent_requests"] == 1


def test_a_transcript_from_before_the_trim_is_not_opened(m, tmp_path, monkeypatch):
    from _measure import setup_subagents
    trims = _setup(m, tmp_path, {"s": [(0, 20_000), LIST, (20_000, 2_000)]})
    old = trims[0]["ts_epoch"] - 60
    os.utime(tmp_path / FILE, (old, old))
    monkeypatch.setattr(setup_subagents, "observe", lambda *a: pytest.fail("opened"))
    assert _row(m, monkeypatch, trims)["subagent_requests"] == 0


def test_a_subagent_from_before_the_trim_or_after_its_end_saves_nothing(m, tmp_path, monkeypatch):
    trims = _setup(m, tmp_path, {"s": [(0, 20_000), LIST, (20_000, 2_000)]}, closed=DAY - timedelta(hours=1))
    assert _row(m, monkeypatch, trims)["subagent_requests"] == 0
    trims[0].update(closed_at=None, ts_epoch=(DAY + timedelta(hours=1)).timestamp())
    assert _row(m, monkeypatch, trims)["subagent_requests"] == 0


def test_a_transcript_is_read_once_and_what_it_showed_outlives_it(m, tmp_path, monkeypatch):
    from _measure import setup_subagents
    trims = _setup(m, tmp_path, {"s": [(0, 20_000), LIST, (20_000, 2_000)]})
    reads, real = [], setup_subagents.observe
    monkeypatch.setattr(setup_subagents, "observe", lambda *a: reads.append(1) or real(*a))
    first = _row(m, monkeypatch, trims)
    assert first["subagent_requests"] == 1 and _row(m, monkeypatch, trims) == first
    (tmp_path / FILE).unlink()
    (tmp_path / FILE).parent.rmdir()
    assert _row(m, monkeypatch, trims) == first and len(reads) == 1
    kept = (Path(m.SNAPSHOT_DIR) / setup_subagents.Cache.NAME).read_text(encoding="utf-8")
    assert "Explore" not in kept and str(tmp_path) not in kept


def test_the_first_call_memory_still_works_beside_the_subagent_memory(tmp_path):
    from _measure import setup_observation_cache, setup_subagents
    first, own = setup_observation_cache.Cache(tmp_path), setup_subagents.Cache(tmp_path, None)
    assert first.version["code"] and own.version["code"] and first.path != own.path and first.version != own.version


def _run(m, tmp_path, steps, owner="run", names=("run",), calls=1, model="claude-opus-5-6"):
    """A delegated run: a whole session, marked by its first prompt, with its own bill."""
    trims = _setup(m, tmp_path, {})
    conn = m._init_trends_db()
    for name in names:
        path = _file(tmp_path, name, steps, run=True)
        _session(conn, m, name, LOCAL, DAY, path=str(path))
        conn.execute("UPDATE session_log SET is_sidechain=1, sidechain_reason='osrc_prompt' WHERE session_uuid=?", (name,))
    _bill(conn, m, tmp_path / "projects/p/run.jsonl", owner, calls=calls, model=model)
    conn.commit()
    conn.close()
    return trims


def test_a_delegated_run_pays_the_list_with_its_first_request(m, tmp_path, monkeypatch):
    row = _row(m, monkeypatch, _run(m, tmp_path, [LIST, (15_000, 9_000), (24_000, 500)]))
    assert (row["requests"], row["subagent_requests"], row["delegated_requests"]) == (12, 0, 2)
    assert (row["read_tokens"], row["write_tokens"]) == (11_000, 1_000)
    assert row["cost_saved_usd"] == pytest.approx(MAIN + 1000 * 5.0 / 1e6 + 1000 * 0.2 / 1e6)


def test_a_delegated_run_without_a_list_or_without_a_price_saves_nothing(m, tmp_path, monkeypatch):
    assert _row(m, monkeypatch, _run(m, tmp_path, [(0, 20_000), (20_000, 900)]))["delegated_requests"] == 0
    conn = m._init_trends_db()
    conn.execute("DELETE FROM session_log")
    conn.execute("DELETE FROM usage_request_claims")
    conn.commit()
    conn.close()
    assert _row(m, monkeypatch, _run(m, tmp_path, [LIST, (0, 20_000)], model=None))["delegated_requests"] == 0


def test_a_delegated_run_a_main_session_holds_too_is_not_counted(m, tmp_path, monkeypatch):
    trims = _run(m, tmp_path, [LIST, (0, 20_000), (20_000, 500)])
    conn = m._init_trends_db()
    _session(conn, m, "main", LOCAL, DAY)
    _bill(conn, m, tmp_path / "projects/p/run.jsonl", "main", calls=0)
    conn.commit()
    conn.close()
    assert _row(m, monkeypatch, trims)["delegated_requests"] == 0


def test_two_copies_of_a_delegated_run_count_once(m, tmp_path, monkeypatch):
    trims = _run(m, tmp_path, [LIST, (0, 20_000), (20_000, 500)])
    copy = tmp_path / "projects/p/copy.jsonl"
    copy.write_bytes((tmp_path / "projects/p/run.jsonl").read_bytes())
    os.utime(copy, (DAY.timestamp(), DAY.timestamp()))
    conn = m._init_trends_db()
    _session(conn, m, "copy", LOCAL, DAY, path=str(copy))
    conn.execute("UPDATE session_log SET is_sidechain=1, sidechain_reason='osrc_prompt' WHERE session_uuid='copy'")
    _bill(conn, m, copy, "copy", calls=0)
    conn.commit()
    conn.close()
    assert _row(m, monkeypatch, trims)["delegated_requests"] == 2


def test_a_bill_of_an_unrelated_run_or_without_calls_is_not_counted(m, tmp_path, monkeypatch):
    steps = [LIST, (0, 20_000), (20_000, 500)]
    trims = _run(m, tmp_path, steps, owner="another run")
    assert _row(m, monkeypatch, trims)["delegated_requests"] == 0
    conn = m._init_trends_db()
    _bill(conn, m, tmp_path / "projects/p/run.jsonl", "run", calls=0)
    conn.commit()
    conn.close()
    assert _row(m, monkeypatch, trims)["delegated_requests"] == 0


def test_a_run_from_before_the_trim_that_went_on_after_it_saves_nothing(m, tmp_path, monkeypatch):
    trims = _run(m, tmp_path, [LIST, (0, 20_000), (20_000, 500)])
    now = datetime.now().timestamp() - 60
    os.utime(tmp_path / "projects/p/run.jsonl", (now, now))
    trims[0]["ts_epoch"] = (DAY + timedelta(minutes=5)).timestamp()
    assert _row(m, monkeypatch, trims)["delegated_requests"] == 0


def test_what_a_delegated_run_showed_outlives_its_transcript(m, tmp_path, monkeypatch):
    trims = _run(m, tmp_path, [LIST, (0, 20_000), (20_000, 500)])
    first = _row(m, monkeypatch, trims)
    (tmp_path / "projects/p/run.jsonl").unlink()
    assert first["delegated_requests"] == 2 and _row(m, monkeypatch, trims) == first
