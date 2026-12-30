import io
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/token-optimizer/scripts"))
import postcompact_note as note


def test_invalid_hook_context_leaves_note_recoverable(tmp_path, monkeypatch):
    assert note.put_aside(tmp_path, "session", "Never rename app.py.",
                          label=note.HEAD, checkpoint_path="", transcript=tmp_path / "missing")
    out = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    response = '{"hookSpecificOutput":{"additionalContext":42}}'

    def run():
        print(response)
        return 0

    assert note.run_with_note({"session_id": "session"}, tmp_path, run) == 0
    assert out.getvalue() == response + "\n"
    assert Path(note.pending_path(tmp_path, "session")).with_suffix(".claimed").is_file()


def test_old_resolver_cannot_settle_the_next_compactions_reread(tmp_path, monkeypatch):
    from contextlib import contextmanager

    import postcompact_reread as reread
    import postcompact_reread_savings as savings

    path = reread.state_path_for(tmp_path, "session")
    entry = {"file_state": reread.FILE_PASSTHROUGH_SMALL}
    old = {"state": reread.SESSION_ACTIVE, "session_id": "session",
           "boundary_key": "old", "generation": 1, "files": {"file": entry}}
    assert reread._atomic_write_json(path, old)
    new = dict(old, boundary_key="new", generation=2)
    lock = reread._session_lock

    @contextmanager
    def compact_before_settlement(*args):
        with lock(*args):
            assert reread._atomic_write_json(path, new)
            yield

    monkeypatch.setattr(reread, "_session_lock", compact_before_settlement)
    assert savings.resolve(None, snapshot_dir=tmp_path)["resolved_zero"] == 0
    assert reread.read_ledger(tmp_path, "session") == new


def test_a_check_that_lost_its_claim_books_nothing(tmp_path, monkeypatch):
    import time
    from datetime import datetime, timezone

    import postcompact_reread as reread
    import postcompact_reread_savings as savings
    from test_postcompact_reread import _FakeFacade, _FakeStore, _init_trends_db, _make_large_py

    monkeypatch.setenv(reread.ENV_STEER_MODE_KEY, "on")
    now, snap, sid = time.time(), tmp_path / "snap", "sess-lost-claim"
    at = lambda s: datetime.fromtimestamp(now + s, tz=timezone.utc).isoformat()  # noqa: E731
    transcript = tmp_path / "projects" / "p" / f"{sid}.jsonl"
    transcript.parent.mkdir(parents=True)
    usage = {"input_tokens": 100, "cache_creation_input_tokens": 25000, "cache_read_input_tokens": 0}
    rows = [{"type": "system", "subtype": "compact_boundary", "uuid": "b", "timestamp": at(-1)}]
    rows += [{"type": "assistant", "requestId": f"r{n}", "timestamp": at(60 + n * 10),
              "message": {"model": "claude-sonnet-4-6", "usage": usage}} for n in range(6)]
    transcript.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    source = _make_large_py(tmp_path / "insisted.py", 420)
    stat = source.stat()
    reread.snapshot_from_store(snap, sid, _FakeStore({str(source): {
        "mtime_ns": stat.st_mtime_ns, "size_bytes": stat.st_size, "ranges_seen": [[100, 30]], "last_access": now,
        "tokens_est": reread._estimate_tokens_from_bytes(stat.st_size)}}), transcript_path=transcript, now_iso=at(0))
    for call in ("i1", "i2"):  # steered, then read in full anyway: a loss to book
        reread.check_pretool_read(snap, session_id=sid, file_path=str(source), offset=0, limit=0,
                                  mode="soft_block", tool_use_id=call)
    loss = savings._steer_loss
    ledger = reread.read_ledger(snap, sid)

    def compact_meanwhile(*args):
        assert reread._atomic_write_json(reread.state_path_for(snap, sid), dict(ledger, boundary_key="next"))
        return loss(*args)

    conn = _init_trends_db(tmp_path / "trends.db")
    where = dict(snapshot_dir=snap, projects_dir=tmp_path / "projects", conn=conn, now=now + 900)
    with monkeypatch.context() as patch:
        patch.setattr(savings, "_steer_loss", compact_meanwhile)
        assert savings.resolve(_FakeFacade(), **where)["inserted"] == 0
    assert reread._atomic_write_json(reread.state_path_for(snap, sid), ledger)

    db = tmp_path / "trends.db"
    count = "SELECT COUNT(*) FROM savings_events"
    conn.commit()
    own = {k: v for k, v in where.items() if k != "conn"} | {"trends_db": db}
    with monkeypatch.context() as patch:  # a full disk: the ledger cannot be written, so nothing is booked
        patch.setattr(reread, "_atomic_write_json", lambda *a, **kw: False)
        assert savings.resolve(_FakeFacade(), **own)["inserted"] == 0
        assert savings.resolve(_FakeFacade(), **where)["inserted"] == 0
        conn.commit()
    assert conn.execute(count).fetchone()[0] == 0
    assert savings.resolve(_FakeFacade(), **where)["inserted"] == 1
