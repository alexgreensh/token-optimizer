"""Savings from before the ledger count only where Claude received a shortened result.

Claude Code stores the whole edited file next to an Edit reply. A file that
contains the words of our pointer was booked as a saving at a guessed size.
"""
import json
import os
import sqlite3
from datetime import datetime, timedelta

import pytest

from test_counted_cumulative import SID, _db, _iso_z, _transcript, m, shortened_result  # noqa: F401

START = datetime(2026, 3, 10, 12)
POINTER = "[Full result archived (40,000 chars). Use 'expand toolu_9' to retrieve.]"


def _result(text, **line):
    return json.dumps(dict({"type": "user", "timestamp": _iso_z(START + timedelta(seconds=80)),
                            "message": {"role": "user", "content": [
                                {"type": "tool_result", "tool_use_id": "toolu_9", "content": text}]}}, **line))


def _edit_reply():
    return _result("The file has been updated successfully.",
                   toolUseResult={"filePath": "/w/pointer.py", "originalFile": "x = 1\n" * 900 + POINTER})


def _session(m, tmp_path, monkeypatch, *lines):
    db = _db(m, tmp_path, monkeypatch)
    path, _ = _transcript(m, tmp_path, monkeypatch, n_turns=6, start=START)
    body = path.read_text().splitlines()
    body[4:4] = lines
    path.write_text("\n".join(body) + "\n")
    old = datetime(2026, 3, 11).timestamp()
    os.utime(path, (old, old))
    return db, path


def _old_row(conn, path, basis, *, version, index=0):
    """A row as earlier versions booked it: a flat size and the full price."""
    detail = {"version": version, "refresh_incomplete": False, "scope": "parent",
              "priced_oneshot_events": 1, "priced_reread_turns": 1}
    if basis:
        detail["magnitude_basis"] = basis
    conn.execute(
        "INSERT INTO counted_reread(event_key,source,session_uuid,event_ts,event_month,tokens,oneshot_usd,"
        "reread_tokens,reread_usd,turns_counted,transcript_mtime,pricing_detail) "
        "VALUES(?,'mk',?,'2026-03-10T12:01:00','2026-03',3100,0.25,6200,7.5,2,?,?)",
        (f"mk:{SID}:{index}", SID, path.stat().st_mtime, json.dumps(detail)))
    conn.commit()


def _page(m):
    """Everything the page shows, without the time it was built."""
    return {key: value for key, value in m._counted_cumulative_summary().items() if key != "period_end"}


def test_an_edited_file_that_quotes_the_pointer_is_no_saving(m, tmp_path, monkeypatch):
    db, _ = _session(m, tmp_path, monkeypatch, _edit_reply())
    with sqlite3.connect(db) as conn:
        assert m._counted_marker_backfill(conn, quiet=True)["done"] is True
        assert conn.execute("SELECT COUNT(*) FROM counted_reread").fetchone()[0] == 0
    assert m._counted_cumulative_summary()["total_usd"] == 0


def test_a_result_that_arrived_shortened_counts_what_was_left_out(m, tmp_path, monkeypatch):
    db, _ = _session(m, tmp_path, monkeypatch, _edit_reply(), shortened_result(START + timedelta(seconds=80)))
    with sqlite3.connect(db) as conn:
        assert m._counted_marker_backfill(conn, quiet=True)["rows_written"] == 1
        # 40,000 characters less than the original, at four characters a token.
        assert conn.execute("SELECT tokens FROM counted_reread").fetchall() == [(10_000,)]
    assert m._counted_cumulative_summary()["total_usd"] > 0


@pytest.mark.parametrize("line", [
    _result("p" * 400 + "\n\n[Full result archived. Use 'expand toolu_9' to retrieve.]"),
    _result("p" * 400 + "\n\n" + POINTER + "\nmore of the file"),
    _result("p" * 50_000 + "\n\n" + POINTER),
    _result("p" * 400 + "\n\n" + POINTER, isSidechain=True),
    _result("p" * 400 + "\n\n" + POINTER, toolUseResult={"type": "text", "file": {"filePath": "/w/notes.md"}}),
    json.dumps({"type": "user", "message": {"role": "user", "content": "p" * 400 + "\n\n" + POINTER}}),
    json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": POINTER}]}}),
    json.dumps({"type": "attachment", "attachment": {"type": "hook_success", "stdout": POINTER}}),
    '{"type": "user", "message": "' + POINTER,
], ids=["no size", "quoted in the middle", "longer than the original", "subagent line", "a file that ends in it", "typed text",
        "Claude's own words", "hook output", "cut-off line"])
def test_anything_else_with_the_words_is_no_saving(m, tmp_path, monkeypatch, line):
    db, _ = _session(m, tmp_path, monkeypatch, line)
    with sqlite3.connect(db) as conn:
        assert m._counted_marker_backfill(conn, quiet=True)["rows_written"] == 0


def test_todays_pointer_wording_is_recognised(m):
    import archive_result
    from _measure import counted_markers
    text = archive_result.build_archive_pointer("p" * 400, 40_000, "toolu_9")
    assert counted_markers.removed_tokens(_result(text)) == [(40_000 - len(text)) // 4]


@pytest.mark.parametrize("basis", ["estimated_marker", "sized_marker", None])
@pytest.mark.parametrize("current", [True, False])
def test_rows_booked_the_old_way_leave_the_count_and_stay_out(m, tmp_path, monkeypatch, basis, current):
    from _measure import counted_closes
    db, path = _session(m, tmp_path, monkeypatch, _edit_reply(), shortened_result(START + timedelta(seconds=80)))
    with sqlite3.connect(db) as conn:
        _old_row(conn, path, basis, version=m._COUNTED_PRICING_VERSION if current else "8")
        before = conn.execute("SELECT * FROM counted_reread").fetchall()
        conn.row_factory = None
        rows, stored, *_ = counted_closes.selected_rows(m, conn)
        assert rows == [] and list(stored) == [f"mk:{SID}:0"], "stored, but not counted"
        assert m._counted_cumulative_summary()["total_usd"] == 0
        # Every later recount: the old row is untouched, the genuine one has its own key.
        for written in (1, 0, 0):
            result = m._counted_marker_backfill(conn, quiet=True)
            assert (result["rows_written"], result["done"]) == (written, True)
            assert conn.execute("SELECT * FROM counted_reread WHERE event_key=?", (f"mk:{SID}:0",)).fetchall() == before
            rows, *_ = counted_closes.selected_rows(m, conn)
            assert [(row["tokens"], row["event_key"]) for row in rows] == [(10_000, f"mk:{SID}:result_pointer:0")]
        # A new pricing version reads everything again and still leaves it out.
        monkeypatch.setattr(m, "_COUNTED_PRICING_VERSION", "test-next")
        m._counted_marker_backfill(conn, quiet=True)
        rows, *_ = counted_closes.selected_rows(m, conn)
        assert [row["event_key"] for row in rows] == [f"mk:{SID}:result_pointer:0"]


@pytest.mark.parametrize("finished", [True, False])
def test_an_install_after_the_old_pass_reads_its_transcripts_once_more(m, tmp_path, monkeypatch, finished):
    """Finished or interrupted: neither the old flag nor the old position may skip a transcript."""
    db, _ = _session(m, tmp_path, monkeypatch, shortened_result(START + timedelta(seconds=80)))
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS token_optimizer_meta (key TEXT PRIMARY KEY, value TEXT)")
        old = [("counted_marker_backfill_cursor", "~"), (m._COUNTED_META_PRICING, m._COUNTED_PRICING_VERSION)]
        conn.executemany("INSERT INTO token_optimizer_meta VALUES(?,?)",
                         old + [("counted_marker_backfill_done", "1")] * finished)
        conn.commit()
        first = m._counted_marker_backfill(conn, quiet=True)
        assert (first["rows_written"], first["done"]) == (1, True)
        rows = conn.execute("SELECT * FROM counted_reread").fetchall()
        page = _page(m)
        # A second page build reads no transcript and changes nothing.
        second = m._counted_marker_backfill(conn, quiet=True)
        assert (second["files_scanned"], second["rows_written"], second["done"]) == (0, 0, True)
        assert conn.execute("SELECT * FROM counted_reread").fetchall() == rows
        assert _page(m) == page and page["total_usd"] > 0


def test_the_full_backfill_reports_no_coverage_for_old_rows(m, tmp_path, monkeypatch):
    db, path = _session(m, tmp_path, monkeypatch, _edit_reply())
    with sqlite3.connect(db) as conn:
        _old_row(conn, path, "estimated_marker", version=m._COUNTED_PRICING_VERSION)
        stats = m._counted_backfill_all(conn, quiet=True)
    assert stats["marker_backfill_done"] is True
    # The number of rows, not the money: a row without a valid price is worth $0 either way.
    assert stats["pricing_coverage"]["events"] == 0
