"""The Codex backfill never holds up the checkpoint, and stops when its time is up.

Before the checkpoint only small outputs are archived, so it can list them; the rest
comes after it is written. The clock is a fake one that only the redactor moves; nothing
here is timed. Invented data. Run: python3 -m pytest tests/test_backfill_order.py -v
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "token-optimizer" / "scripts"))
import credential_patterns as cp  # noqa: E402
import measure  # noqa: E402
import path_privacy  # noqa: E402
import session_store  # noqa: E402

CEILING = path_privacy.ARCHIVE_CEILING
BIG = 1_100_000


def _item(i, body, **more):
    return {"tool_use_id": f"call_{i}", "tool_name": "shell", "tool_type": "codex", "command_or_path": "demo",
            "output": body, "timestamp": f"2026-11-30T00:00:{i:02d}Z", **more}


@pytest.fixture()
def bf(tmp_path, monkeypatch):
    class B:
        now, cost, seen, events = 0.0, 0.0, [], []
        items = []
        arch = tmp_path / "arch"

        def run(self, *items, **kw):
            self.items, self.seen = list(items), []
            measure._codex_backfill_tool_archive(filepath=str(fake), session_id="sess-order", **kw)
            return sorted(p.stem for p in self.arch.glob("call_*.json"))
    b = B()
    b.seen, b.events = [], []
    fake = tmp_path / "rollout.jsonl"
    fake.write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(session_store, "SessionStore", lambda sid: None)
    monkeypatch.setattr(measure, "_use_codex_session_adapter", lambda *a: True)
    monkeypatch.setattr(measure, "_archive_dir_for_session", lambda sid: b.arch)
    monkeypatch.setattr(measure.codex_session, "iter_tool_outputs", lambda *a, **k: list(b.items))
    monkeypatch.setattr(cp, "get_custom_patterns", lambda: [])
    monkeypatch.setattr(path_privacy, "_clock", lambda: b.now, raising=False)
    real = cp.redact_credentials

    def redact(text, **kw):
        if len(text) > 1000:
            b.seen.append(len(text))
            b.events.append(("redact", len(text)))
            b.now += b.cost
        return real(text, **kw)
    monkeypatch.setattr(cp, "redact_credentials", redact)
    return b


def test_the_loop_stops_when_its_time_is_up_and_the_next_run_goes_on(bf):
    items = [_item(i, f"line {i}\n" * 800) for i in range(5)]
    bf.cost = 0.9
    assert bf.run(*items) == ["call_0", "call_1", "call_2"]
    assert bf.run(*items) == [f"call_{i}" for i in range(5)] and len(bf.seen) == 2


def test_a_fast_redactor_is_never_stopped(bf):
    assert len(bf.run(*[_item(i, f"line {i}\n" * 800) for i in range(20)])) == 20


def test_an_archived_output_is_not_redacted_again(bf):
    item = _item(1, "line\n" * 2000)
    assert bf.run(item) == ["call_1"] and bf.seen
    assert bf.run(item) == ["call_1"] and bf.seen == []


@pytest.mark.parametrize("change", [{"output": "other\n" * 2000}, {"timestamp": "2026-11-30T09:00:00Z", "output": "lime\n" * 2000},
                                    {"tool_type": "exec_command_end", "output": "lime\n" * 2000}], ids=["size", "time", "type"])
def test_the_same_id_with_another_record_is_still_kept(bf, change):
    bf.run(_item(1, "line\n" * 2000))
    assert len(bf.run({**_item(1, "line\n" * 2000), **change})) == 2


def test_both_records_of_one_id_are_known_the_next_time(bf):
    pair = [_item(1, "line\n" * 2000), {**_item(1, "lime\n" * 2000), "tool_type": "exec_command_end"}]
    assert len(bf.run(*pair)) == 2
    assert len(bf.run(*pair)) == 2 and bf.seen == []


def test_an_entry_that_was_cleaned_up_is_archived_again(bf):
    item = _item(1, "line\n" * 2000)
    bf.run(item)
    (bf.arch / "call_1.json").rename(bf.arch / "gone")
    assert bf.run(item) == ["call_1"]


def test_without_a_time_the_record_is_not_taken_as_known(bf):
    item = _item(1, "line\n" * 2000, timestamp=None)
    bf.run(item)
    bf.run(item)
    assert bf.seen


@pytest.mark.parametrize("line", ['"text"\n', "[1]\n", "{}\n", '{"source": 5, "path": 7}\n', '{"source": [[1], {}, 2, 3], "path": "x"}\n', "\x00\n"])
def test_a_damaged_manifest_line_is_passed_over(bf, line):
    bf.arch.mkdir(mode=0o700)
    (bf.arch / "manifest.jsonl").write_text(line, encoding="utf-8")
    assert bf.run(_item(1, "line\n" * 2000)) == ["call_1"]


@pytest.mark.parametrize("refused", ["x" * (CEILING + 1), " " * CEILING, (" " * 1000 + "\n") * 6000 + "x"],
                         ids=["one-long-line", "blank", "padding-to-the-cut"])
def test_a_refused_output_does_not_use_the_budget_of_the_others(bf, refused):
    body = "abcdefghij\n" * 450_000
    kept = bf.run(_item(0, body), _item(1, body + "x"), _item(2, refused), _item(3, refused))
    assert kept == ["call_0", "call_1"] and sum(bf.seen) <= 2 * CEILING + 1000


def test_with_user_patterns_an_output_over_the_ceiling_uses_nothing(bf, monkeypatch):
    import re
    monkeypatch.setattr(cp, "get_custom_patterns", lambda: [("mine", re.compile("zzz"))])
    body = "abcdefghij\n" * 450_000
    assert bf.run(_item(0, body), _item(1, body + "x"), _item(2, body * 2), _item(3, body * 2)) == ["call_0", "call_1"]


def test_a_broken_pattern_file_archives_nothing_and_raises_nothing(bf, monkeypatch):
    def broken():
        raise cp.RedactionConfigError("invented")
    monkeypatch.setattr(cp, "get_custom_patterns", broken)
    assert bf.run(_item(1, "line\n" * 2000)) == []


def test_a_limit_leaves_the_large_ones_for_later(bf):
    items = [_item(0, "x" * BIG + "\n"), _item(1, "line\n" * 2000)]
    assert bf.run(*items, budget=path_privacy.BEFORE_CHECKPOINT) == ["call_1"]
    assert bf.run(*items) == ["call_0", "call_1"] and bf.seen == [BIG + 1]


@pytest.fixture()
def capture(bf, tmp_path, monkeypatch):
    """compact_capture on an invented transcript, with the order of what it does."""
    fake = tmp_path / "rollout-order.jsonl"
    fake.write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(measure, "CHECKPOINT_DIR", tmp_path / "checkpoints")
    monkeypatch.setattr(measure, "SNAPSHOT_DIR", tmp_path)
    monkeypatch.setattr(measure, "_archive_dir_for_session", lambda sid: tmp_path / "tool-archive" / sid)
    monkeypatch.setattr(measure, "_confine_transcript_path", lambda p: fake)
    real = measure._write_checkpoint_atomic

    def write(path, text):
        bf.events.append(("write", path.suffix))
        return real(path, text)
    monkeypatch.setattr(measure, "_write_checkpoint_atomic", write)

    def run(*items, **kw):
        bf.items = list(items)
        bf.events.clear()
        path = measure.compact_capture(transcript_path=str(fake), session_id="sess-order", trigger="end", **kw)
        done = sorted(p.stem for p in (tmp_path / "tool-archive" / "sess-order").glob("call_*.json"))
        return Path(path).read_text(encoding="utf-8"), done
    return run


def test_the_checkpoint_is_written_before_a_large_output_is_redacted(bf, capture):
    _text, done = capture(_item(0, "x" * BIG + "\n"), _item(1, "line\n" * 2000), backfill_tools=True)
    assert done == ["call_0", "call_1"]
    last_write = max(i for i, e in enumerate(bf.events) if e[0] == "write")
    large = [i for i, e in enumerate(bf.events) if e[0] == "redact" and e[1] >= BIG]
    assert large and min(large) > last_write
    before = sum(e[1] for e in bf.events[:last_write] if e[0] == "redact")
    assert before <= path_privacy.BEFORE_CHECKPOINT + 100_000


def test_the_checkpoint_still_lists_what_this_run_archived(bf, capture):
    text, _done = capture(_item(1, "line\n" * 2000), backfill_tools=True)
    assert "call_1" in text


def test_a_process_ended_during_the_large_output_already_has_its_checkpoint(bf, capture, tmp_path, monkeypatch):
    class Ended(BaseException):
        pass
    real = cp.redact_credentials

    def redact(text, **kw):
        if len(text) >= BIG:
            raise Ended
        return real(text, **kw)
    monkeypatch.setattr(cp, "redact_credentials", redact)
    with pytest.raises(Ended):
        capture(_item(0, "x" * BIG + "\n"), _item(1, "line\n" * 2000), backfill_tools=True)
    written = {p.suffix for p in (tmp_path / "checkpoints").iterdir()}
    assert {".md", ".json"} <= written


def test_a_failing_backfill_never_costs_the_checkpoint(bf, capture, monkeypatch):
    def fails(**kw):
        raise RuntimeError("invented")
    monkeypatch.setattr(measure, "_codex_backfill_tool_archive", fails)
    assert capture(_item(1, "line\n" * 2000), backfill_tools=True)[0]


def test_no_backfill_unless_it_is_asked_for(bf, capture):
    assert capture(_item(1, "line\n" * 2000))[1] == []


@pytest.mark.parametrize("asked", [True, False])
def test_a_missing_redaction_module_never_costs_the_checkpoint(bf, capture, monkeypatch, asked):
    # Dropped while the backfill is being prepared; the render needs it again later.
    import builtins
    real, depth = builtins.__import__, []

    def refuse(name, *a, **k):
        if name == "path_privacy" and sys._getframe(1).f_code.co_name in ("compact_capture", "_backfill"):
            depth.append(name)
            raise ImportError("invented")
        return real(name, *a, **k)
    monkeypatch.setattr(builtins, "__import__", refuse)
    assert capture(_item(1, "line\n" * 2000), backfill_tools=asked)[0]
    assert bool(depth) is asked
