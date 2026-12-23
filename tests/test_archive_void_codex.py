"""Archive rows on Codex threads count only when the rollout shows the pointer.

The rollout is what the model saw. When it runs past the event and holds no
pointer-sized output next to it, the "replaced" row saved nothing and is
excluded from counted totals through the void-evidence table (the ledger row
itself is never touched).
"""
import importlib
import io
import json
import random
import shutil
import subprocess
import sys
import tracemalloc
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from _archive_fixtures import confirm_archive

SCRIPTS = Path(__file__).resolve().parent.parent / "skills" / "token-optimizer" / "scripts"
THREAD = "019e98d1-0848-7123-a5a4-0f87980fdd02"
CHILD = "019e98d1-9999-7123-a5a4-0f87980fdd03"
WHEN = datetime(2026, 6, 10, 10, 0, 30, tzinfo=timezone.utc)


@pytest.fixture()
def m(monkeypatch, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("TOKEN_OPTIMIZER_SNAPSHOT_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    sys.path.insert(0, str(SCRIPTS))
    sys.modules.pop("measure", None)
    mod = importlib.import_module("measure")
    importlib.reload(mod)
    mod._init_trends_db().close()
    yield mod, home
    sys.modules.pop("measure", None)


def _rollout(home, outputs, name=None, end=None):
    day = home / ".codex" / "sessions" / "2026" / "06" / "10"
    day.mkdir(parents=True, exist_ok=True)
    path = day / (name or ("rollout-2026-06-10T10-00-00-%s.jsonl" % THREAD))
    lines = [{"timestamp": "2026-06-10T10:00:00.000Z", "type": "session_meta", "payload": {"id": THREAD}}]
    for offset, output in outputs:
        lines.append({"timestamp": (WHEN + timedelta(seconds=offset)).isoformat().replace("+00:00", "Z"),
                      "type": "response_item", "payload": {"type": "function_call_output", "call_id": "c", "output": output}})
    lines.append({"timestamp": (end or WHEN + timedelta(minutes=5)).isoformat().replace("+00:00", "Z"),
                  "type": "event_msg", "payload": {"type": "token_count"}})
    path.write_text("\n".join(map(json.dumps, lines)) + "\n")
    return path


def _archive(conn, sid=THREAD, when=WHEN, orig=40000, comp=1500):
    event = conn.execute(
        "INSERT INTO savings_events (timestamp, event_type, tokens_saved, cost_saved_usd, session_id, detail) VALUES (?,?,?,?,?,?)",
        (when.astimezone().replace(tzinfo=None).isoformat(), "tool_archive", 9000, 0.03, sid,
         "replaced mcp__docs__fetch (%s chars -> %s chars)" % (format(orig, ","), format(comp, ","))))
    confirm_archive(conn, event.lastrowid, sid)
    conn.commit()


def _counted(m, conn):
    return conn.execute("SELECT count(*) FROM " + m._counted_table(conn, "savings_events")).fetchone()[0]


def _collect(m):
    from _measure import archive_void_evidence as av
    conn = m._init_trends_db()
    try:
        return av.collect(conn, max_sessions=None)
    finally:
        conn.close()


def _count(m):
    conn = m._init_trends_db()
    try:
        return _counted(m, conn), conn.execute("SELECT count(*) FROM savings_events").fetchone()[0]
    finally:
        conn.close()


def test_full_output_in_rollout_voids_the_row(m):
    mod, home = m
    _rollout(home, [(1, "x" * 40000)])
    conn = mod._init_trends_db(); _archive(conn); conn.close()
    assert _collect(mod)["proven"] == 1
    assert _count(mod) == (0, 1)


def test_pointer_in_rollout_keeps_the_row(m):
    mod, home = m
    _rollout(home, [(1, "p" * 1480)])
    conn = mod._init_trends_db(); _archive(conn); conn.close()
    assert _collect(mod)["proven"] == 0
    assert _count(mod) == (1, 1)


def test_rollout_still_being_written_gives_no_verdict(m):
    mod, home = m
    _rollout(home, [], end=WHEN - timedelta(seconds=5))
    conn = mod._init_trends_db(); _archive(conn); conn.close()
    out = _collect(mod)
    assert out["proven"] == 0 and out["pending"] == 1
    assert _count(mod) == (1, 1)


def test_continued_thread_files_are_read_together(m):
    mod, home = m
    _rollout(home, [], end=WHEN - timedelta(minutes=10))
    _rollout(home, [(2, [{"type": "input_text", "text": "y" * 40000}])],
             name="rollout-2026-06-10T10-20-00-%s_%s.jsonl" % (THREAD, CHILD))
    conn = mod._init_trends_db(); _archive(conn); conn.close()
    assert _collect(mod)["proven"] == 1
    assert _count(mod) == (0, 1)


def test_evidence_goes_stale_when_the_rollout_changes(m):
    mod, home = m
    path = _rollout(home, [(1, "x" * 40000)])
    conn = mod._init_trends_db(); _archive(conn); conn.close()
    _collect(mod)
    assert _count(mod) == (0, 1)
    path.write_text(path.read_text() + "\n")
    assert _count(mod) == (1, 1)


def test_session_without_rollout_or_transcript_is_untouched(m):
    mod, home = m
    (home / ".codex" / "sessions").mkdir(parents=True)
    conn = mod._init_trends_db(); _archive(conn, sid="aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"); conn.close()
    assert _collect(mod) == {"scanned": 0, "proven": 0, "pending": 0}
    assert _count(mod) == (1, 1)


@pytest.mark.skipif(not shutil.which("zstd"), reason="zstd CLI not installed")
def test_compressed_rollout_is_read(m):
    mod, home = m
    path = _rollout(home, [(1, "x" * 40000)])
    subprocess.run(["zstd", "-q", "--rm", str(path)], check=True)
    conn = mod._init_trends_db(); _archive(conn); conn.close()
    assert _collect(mod)["proven"] == 1
    assert _count(mod) == (0, 1)


# --- compressed logs: one line at a time, on each of the three ways to unpack them ---

def _package():
    """A stand-in for the zstandard package: a cut-off file ends quietly, a broken one is an error of its own."""
    class Decompressor:
        def stream_reader(self, raw, read_across_frames=False):
            assert read_across_frames  # without it, it stops after the first frame and says nothing
            with raw:
                done = subprocess.run(["zstd", "-dc"], input=raw.read(), capture_output=True, check=False)
            if not done.stdout:
                raise RuntimeError("unknown frame")
            return io.BytesIO(done.stdout)
    return types.SimpleNamespace(ZstdDecompressor=Decompressor)


@pytest.fixture(params=["library", "package", "program"])
def codex(request, m, monkeypatch):
    if not shutil.which("zstd"):
        pytest.skip("zstd CLI not installed")
    module = importlib.import_module("_measure.archive_void_codex")
    if request.param == "library":
        pytest.importorskip("compression.zstd")
    else:
        monkeypatch.setitem(sys.modules, "compression", None)
        monkeypatch.setitem(sys.modules, "zstandard", _package() if request.param == "package" else None)
    return module, m[1], request.param


def _packed(home, count=40, size=30000):
    """A log whose lines do not compress to nothing, so half of the file is about half of the lines."""
    draw = random.Random(1)
    plain = _rollout(home, [(i, "%0*x" % (size, draw.getrandbits(size * 4))) for i in range(count)])
    subprocess.run(["zstd", "-q", "-k", str(plain)], check=True)
    return plain, plain.with_name(plain.name + ".zst")


def test_a_compressed_log_answers_like_the_plain_one(codex):
    module, home, _way = codex
    plain, packed = _packed(home)
    answer = module.outputs(packed)
    assert answer == module.outputs(plain) and len(answer[0]) == 40


def test_a_log_in_several_frames_is_read_to_its_end(codex):
    module, home, _way = codex
    plain, packed = _packed(home)
    lines = plain.read_bytes().splitlines(True)
    packed.write_bytes(b"".join(subprocess.run(["zstd", "-qc"], input=b"".join(part), capture_output=True, check=True).stdout
                                for part in (lines[:20], lines[20:])))
    assert module.outputs(packed) == module.outputs(plain)


def test_a_cut_off_or_broken_log_has_no_answer(codex):
    module, home, _way = codex
    _plain, packed = _packed(home)
    whole = packed.read_bytes()
    packed.write_bytes(whole[:len(whole) // 2])
    assert module.outputs(packed) is None
    packed.write_bytes(b"no log at all" * 100)
    assert module.outputs(packed) is None


def test_a_compressed_log_is_never_held_whole(codex):
    module, home, way = codex
    if way == "package":
        pytest.skip("the stand-in holds the whole file itself")
    _plain, packed = _packed(home, count=400, size=100000)
    tracemalloc.start()
    try:
        assert len(module.outputs(packed)[0]) == 400
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 8_000_000, peak


def test_a_long_log_rests_on_the_way(codex, monkeypatch):
    module, home, _way = codex
    _plain, packed = _packed(home, count=100, size=100000)
    rests = []
    monkeypatch.setattr(module.report_work, "checkpoint", lambda: rests.append(1))
    module.outputs(packed)
    assert len(rests) == 2


def test_without_any_way_to_unpack_there_is_no_answer(m, monkeypatch):
    module = importlib.import_module("_measure.archive_void_codex")
    path = _rollout(m[1], [(1, "x")])
    packed = path.rename(path.with_name(path.name + ".zst"))
    for name in ("compression", "zstandard"):
        monkeypatch.setitem(sys.modules, name, None)
    monkeypatch.setattr(module.shutil, "which", lambda _name: None)
    assert module.outputs(packed) is None


@pytest.mark.skipif(not shutil.which("zstd"), reason="zstd CLI not installed")
def test_a_reader_that_stops_early_leaves_no_program_behind(m, monkeypatch):
    module = importlib.import_module("_measure.archive_void_codex")
    _plain, packed = _packed(m[1], count=100, size=100000)
    tool = module._Tool(["zstd", "-dc", "--", str(packed)])
    monkeypatch.setattr(module, "_unpacked", lambda _path: tool)
    lines = module._bounded(packed)
    next(lines)
    lines.close()
    assert tool.process.returncode is not None and tool.timer.finished.is_set()
