"""Post-compaction levers against the order real sessions run in.

Claude Code runs SessionStart(compact) hooks BEFORE it writes compact_boundary
(127 of 130 real compactions sampled). Every fixture here follows that order.
"""
from __future__ import annotations

import contextlib
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import time

import pytest

from test_postcompact_reread import _FakeFacade, _FakeStore, _init_trends_db, _make_large_py
from test_postcompact_restore import BLOATED_CHECKPOINT, HOST_SUMMARY, SID, _write_cp, m  # noqa: F401

import postcompact_reread as prr
import postcompact_reread_savings as prrs
import postcompact_restore as pcr
import postcompact_savings as pcs

MODEL = "claude-sonnet-4-6"
DECISION = "Use full jitter capped at 8 seconds per attempt for 503 responses."
NOW = time.time()


def _at(seconds: float) -> str:
    return datetime.fromtimestamp(NOW + seconds, tz=timezone.utc).isoformat()


def _turn(seconds: float, rid: str) -> dict:
    return {"type": "assistant", "requestId": rid, "sessionId": SID, "timestamp": _at(seconds), "message": {
        "id": rid, "model": MODEL, "role": "assistant", "content": [{"type": "text", "text": "ok"}],
        "usage": {"input_tokens": 10, "cache_creation_input_tokens": 100, "cache_read_input_tokens": 20000}}}


def _boundary(seconds: float, uid: str) -> dict:
    return {"type": "system", "subtype": "compact_boundary", "uuid": uid, "timestamp": _at(seconds)}


def _head(proj: Path) -> dict:
    return {"type": "user", "sessionId": SID, "cwd": str(proj), "timestamp": _at(-1000),
            "message": {"role": "user", "content": "Add backoff"}}


def _write(path: Path, rows: list) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return path


@pytest.fixture(autouse=True)
def _long_way(monkeypatch):
    """The shortened long note: other hosts, and Claude Code with the list of ranges switched on.
    Claude Code's default is test_postcompact_note.py."""
    monkeypatch.setenv("TOKEN_OPTIMIZER_POSTCOMPACT_REREAD_STEER", "on")


def _restore(mod, tp: Path, proj: Path) -> str:
    mod.hook_input = {"session_id": SID, "transcript_path": str(tp), "source": "compact", "cwd": str(proj)}
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        mod.compact_restore(session_id=SID, is_compact=True, cwd=str(proj))
    return buf.getvalue()


def test_second_compaction_keeps_a_decision_only_the_first_summary_had(m) -> None:  # noqa: F811
    mod, cp_dir, _snap, claude_dir, tmp = m
    proj = tmp / "workproj"
    proj.mkdir()
    _write_cp(cp_dir, SID, BLOATED_CHECKPOINT, project_cwd=str(proj))
    tp = _write(claude_dir / "projects" / "proj" / f"{SID}.jsonl", [
        _head(proj), _boundary(-500, "first"),
        {"type": "user", "isCompactSummary": True, "timestamp": _at(-499), "message": {"role": "user", "content": HOST_SUMMARY}},
        _turn(-400, "r1"),
    ])
    assert DECISION in HOST_SUMMARY and DECISION in BLOATED_CHECKPOINT
    assert DECISION in _restore(mod, tp, proj)


def test_only_requests_after_the_compaction_are_credited(tmp_path: Path) -> None:
    snap, projects = tmp_path / "snap", tmp_path / "projects"
    _write(projects / "p" / f"{SID}.jsonl", [
        *[_turn(-900 + i, f"before{i}") for i in range(5)],
        _boundary(3, "real"), _turn(10, "after1"), _turn(20, "after2"),
        _boundary(500, "next"), _turn(510, "later"),
    ])
    pcr.record_restore_marker(
        snap, session_id=SID, boundary_key="cp:x", boundary_ts="", mode="on", raw_tokens=900, lean_tokens=100,
        tokens_saved=800, payload_sha256="a", checkpoint_sha256="b", model=MODEL, now_iso=_at(0))
    conn = _init_trends_db(tmp_path / "t.db")
    conn.execute("INSERT INTO savings_events (timestamp, event_type) VALUES ('x', 'callers_own_row')")
    pcs.resolve(_FakeFacade(), snapshot_dir=snap, projects_dir=projects, conn=conn, now=NOW + 900)
    rows = conn.execute("SELECT tokens_saved FROM savings_events WHERE event_type = ?", (pcr.EVENT_TYPE,)).fetchall()
    assert rows == [(1600,)]
    # The caller still owns its transaction.
    conn.rollback()
    assert conn.execute("SELECT COUNT(*) FROM savings_events").fetchone() == (0,)


def test_a_compaction_nobody_continued_earns_nothing(tmp_path: Path) -> None:
    snap, projects = tmp_path / "snap", tmp_path / "projects"
    _write(projects / "p" / f"{SID}.jsonl", [_turn(-900, "before"), _boundary(3, "real")])
    pcr.record_restore_marker(
        snap, session_id=SID, boundary_key="cp:x", boundary_ts=_at(3), mode="on", raw_tokens=900, lean_tokens=100,
        tokens_saved=800, payload_sha256="a", checkpoint_sha256="b", model=MODEL, now_iso=_at(0))
    conn = _init_trends_db(tmp_path / "t.db")
    for now in (NOW + 900, NOW + 90_000):
        pcs.resolve(_FakeFacade(), snapshot_dir=snap, projects_dir=projects, conn=conn, now=now)
    assert conn.execute("SELECT COUNT(*) FROM savings_events").fetchone() == (0,)
    assert pcr.read_state(snap, SID)["state"] == pcr.STATE_RESOLVED_ZERO_DELTA


def test_credit_equals_what_the_hook_stopped_printing(m, monkeypatch) -> None:  # noqa: F811
    """The old restore cut its body at 4,000 characters. Text past the cut was never sent."""
    mod, cp_dir, snap, claude_dir, tmp = m
    proj = tmp / "workproj"
    proj.mkdir()
    done = "\n".join(f"- [x] Finished requirement number {i} with a fairly long description" for i in range(300))
    _write_cp(cp_dir, SID, f"## Current direction\n- Ship it\n\n## Requirements\n{done}\n", project_cwd=str(proj))
    tp = _write(claude_dir / "projects" / "proj" / f"{SID}.jsonl", [_head(proj), _turn(-400, "r1")])
    monkeypatch.setenv(pcr.ENV_MODE_KEY, "off")
    before = pcr._estimate_tokens(_restore(mod, tp, proj))
    pcr.state_path_for(snap, SID).unlink()
    monkeypatch.setenv(pcr.ENV_MODE_KEY, "on")
    after = pcr._estimate_tokens(_restore(mod, tp, proj))
    credited = pcr.read_state(snap, SID)["tokens_saved"]
    assert before - after > 500
    assert credited == pytest.approx(before - after, rel=0.05)


@pytest.mark.parametrize("ranges_before, body, credited", [
    ([[0, 0], [140, 40]], True, True),
    ([[140, 40]], True, False),          # always read in ranges: nothing was avoided
    ([[0, 0], [140, 40]], False, False),  # the hint was never shown
])
def test_ranged_read_is_credited_only_when_we_caused_it(tmp_path: Path, ranges_before, body, credited) -> None:
    snap, projects = tmp_path / "snap", tmp_path / "projects"
    big = _make_large_py(tmp_path / "engine.py")
    st = os.stat(big)
    store = _FakeStore({str(big): {"mtime_ns": st.st_mtime_ns, "size_bytes": st.st_size, "last_access": NOW,
                                   "tokens_est": st.st_size // 3, "ranges_seen": ranges_before}}, {str(big)})
    prr.snapshot_from_store(snap, SID, store)
    if body:
        hint = prr.merge_checkpoint_ranges_and_format_hints(
            snap, session_id=SID, checkpoint_body=f"## Modified Files\n- {big} (140-179) [edited]\n",
            boundary_key="cp:1", model=MODEL)
        assert "engine.py" in hint
    prr.check_pretool_read(snap, session_id=SID, file_path=str(big), offset=100, limit=120, mode="soft_block", tool_use_id="t1")
    entry = prr.read_ledger(snap, SID)["files"][prr.path_key_for(str(big))]
    assert entry["file_state"] == prr.FILE_RANGED_FOLLOWED
    start = time.time() - NOW
    _write(projects / "p" / f"{SID}.jsonl", [
        _turn(-900, "before"), _boundary(start + 1, "real"), _turn(start + 30, "a"), _turn(start + 60, "b")])
    conn = _init_trends_db(tmp_path / "t.db")
    args = dict(snapshot_dir=snap, projects_dir=projects, conn=conn)
    prrs.resolve(_FakeFacade(), now=time.time() + 70, **args)
    assert conn.execute("SELECT COUNT(*) FROM savings_events").fetchone() == (0,), "a widening re-read could still follow"
    prrs.resolve(_FakeFacade(), now=time.time() + 900, **args)
    rows = conn.execute("SELECT detail FROM savings_events").fetchall()
    assert len(rows) == int(credited)
    if credited:
        assert json.loads(rows[0][0])["turns_counted"] == 2


def test_new_compaction_does_not_inherit_the_old_times(tmp_path: Path) -> None:
    snap = tmp_path / "snap"
    big = _make_large_py(tmp_path / "engine.py")
    body = f"## Modified Files\n- {big} (140-179) [edited]\n"
    prr.merge_checkpoint_ranges_and_format_hints(snap, session_id=SID, checkpoint_body=body, boundary_key="cp:1", boundary_ts=_at(-5000))
    first = prr.read_ledger(snap, SID)
    time.sleep(0.01)
    prr.merge_checkpoint_ranges_and_format_hints(
        snap, session_id=SID, checkpoint_body=body.replace("140-179", "10-20"), boundary_key="cp:2")
    second = prr.read_ledger(snap, SID)
    assert (second["boundary_key"], second["boundary_ts"]) == ("cp:2", "")
    assert second["recorded_at"] > first["recorded_at"]
