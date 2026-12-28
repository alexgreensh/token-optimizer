"""A quality refresh that goes on where the last one stopped equals one from the start."""
from __future__ import annotations

import importlib
import json
import os
import random
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "token-optimizer" / "scripts"
sys.path.insert(0, str(SCRIPTS))


@pytest.fixture
def measure(monkeypatch, tmp_path):
    for key in [k for k in os.environ if k.startswith(("CLAUDE_", "TOKEN_OPTIMIZER_", "CODEX_"))]:
        monkeypatch.delenv(key)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("TOKEN_OPTIMIZER_SNAPSHOT_DIR", str(tmp_path / "snap"))
    sys.modules.pop("measure", None)
    module = importlib.import_module("measure")
    monkeypatch.setattr(module, "QUALITY_CACHE_DIR", tmp_path / "cache")
    return module


def _rows(seed: int, count: int) -> list[dict]:
    """Every kind of record the scan keeps state about, in a random order."""
    rnd = random.Random(seed)
    rows, open_calls, call = [], [], 0
    for i in range(count):
        base = {"uuid": f"n{i}", "cwd": "/p", "timestamp": "2026-12-01T%02d:%02d:%02d.000Z" % (i // 3600, i // 60 % 60, i % 60)}
        if rnd.random() < 0.15:
            base["isSidechain"] = True
        kind = rnd.choices(["user", "say", "tool", "result", "compact", "restore", "loop", "reminder", "odd"],
                           [4, 4, 8, 7, 0.6, 0.6, 0.4, 0.6, 0.5])[0]
        usage = {"input_tokens": 5, "cache_read_input_tokens": rnd.randrange(150_000), "output_tokens": 40}
        if kind == "user":
            row = {"type": "user", "isMeta": rnd.random() < 0.2,
                   "message": {"content": " ".join(["fix the parser"] * rnd.randrange(1, 8))}}
        elif kind == "say":
            row = {"type": "assistant", "message": {
                "model": rnd.choice(["claude-opus-5-5", "claude-sonnet-5-5"]), "usage": usage,
                "stop_reason": rnd.choice(["end_turn", "tool_use"]),
                "content": [{"type": "text", "text": rnd.choice(["I decided to use plan B because it is short.", "Done."])}]}}
        elif kind == "tool":
            call += 1
            name = rnd.choice(["Read", "Edit", "Bash", "Agent", "Write"])
            path = f"/p/f{rnd.randrange(5)}.py"
            given = {"Bash": {"command": f"ls {rnd.randrange(3)}"}, "Agent": {"prompt": "survey", "description": "d"}}
            open_calls.append(f"t{call}")
            row = {"type": "assistant", "message": {"usage": usage, "content": [
                {"type": "tool_use", "id": f"t{call}", "name": name, "input": given.get(name, {"file_path": path})}]}}
        elif kind == "result" and open_calls:
            done = open_calls.pop(rnd.randrange(len(open_calls)))
            row = {"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": done, "is_error": rnd.random() < 0.3,
                 "content": rnd.choice(["ok", "Error: no such file", "x" * 9000])}]}}
        elif kind == "compact":
            base.pop("isSidechain", None)
            row = {"type": "system", "subtype": "compact_boundary",
                   "compactMetadata": {"trigger": "auto", "preTokens": 160_000, "postTokens": 20_000}}
        elif kind == "restore":
            row = {"type": "attachment", "attachment": {"type": "hook_success", "stdout": "[Token Optimizer] Restored checkpoint", "content": "[Token Optimizer] Restored checkpoint"}}
        elif kind == "loop":
            row = {"type": "attachment", "attachment": {"type": "hook_success", "stdout": "[Token Optimizer] Loop: 4 similar messages", "content": "[Token Optimizer] Loop: 4 similar messages"}}
        elif kind == "reminder":
            row = {"type": "system", "message": "<system-reminder>same text</system-reminder>"}
        else:
            row = {"type": "tool_result", "message": {"content": "odd"}}
        rows.append({**base, **row})
    return rows


def _same(resumed: dict, full: dict) -> None:
    assert set(resumed) == set(full)
    for key in full:
        if key == "_parsed_from_offset":
            continue
        if key == "decisions":  # the text is not stored, only where each one was
            assert [d[0] for d in resumed[key]] == [d[0] for d in full[key]]
            continue
        assert json.dumps(resumed[key], default=list) == json.dumps(full[key], default=list), key
        assert type(resumed[key]) is type(full[key]), key


@pytest.mark.parametrize("seed", range(12))
def test_a_resumed_scan_equals_a_full_one(measure, monkeypatch, tmp_path, seed):
    """Append in random pieces, some ending inside a line, and scan after each."""
    from _measure import quality_resume
    monkeypatch.setattr(quality_resume, "_MIN_NEW_BYTES", 0)
    data = "".join(json.dumps(row) + "\n" for row in _rows(seed, 160)).encode()
    path, cache = tmp_path / "s.jsonl", tmp_path / "cache" / "quality-cache-s.json"
    rnd, at, bookmark, resumed_scans = random.Random(seed + 1000), 0, None, 0
    with path.open("ab") as stream:
        while at < len(data):
            end = rnd.randrange(at, len(data) + 1) if rnd.random() < 0.5 else data.find(b"\n", rnd.randrange(at, len(data))) + 1
            end = min(max(end, at + 1), at + 6000, len(data))
            stream.write(data[at:end])
            stream.flush()
            at = end
            with quality_resume.beside(cache):
                resumed = measure._parse_jsonl_for_quality(path, bookmark)
            _same(resumed, measure._parse_jsonl_for_quality(path))
            bookmark = resumed["_quality_checkpoint"]
            resumed_scans += resumed["_parsed_from_offset"] > 0
    assert resumed_scans > 5
    assert "decided to use plan" not in quality_resume.path_for(cache).read_text(encoding="utf-8")


@pytest.mark.parametrize("change", ["replaced", "truncated", "rewritten at the end", "damaged state", "old version", "no state"])
def test_a_state_that_no_longer_fits_means_a_scan_from_the_start(measure, tmp_path, change):
    from _measure import quality_resume
    rows = [json.dumps(row) + "\n" for row in _rows(3, 120)]
    rows.append(json.dumps({"type": "user", "uuid": "last", "cwd": "/p", "message": {"content": "thanks"}}) + "\n")
    path, cache = tmp_path / "s.jsonl", tmp_path / "cache" / "quality-cache-s.json"
    path.write_text("".join(rows))
    with quality_resume.beside(cache):
        measure._parse_jsonl_for_quality(path)
    state = quality_resume.path_for(cache)
    assert state.exists()
    if change == "replaced":
        other = tmp_path / "other"
        other.write_text("".join(rows[5:]))
        other.replace(path)
    elif change == "truncated":
        path.write_text("".join(rows[:40]))
    elif change == "rewritten at the end":
        path.write_text("".join(rows[:-1]) + rows[-1].replace('"cwd": "/p"', '"cwd": "/q"'))
    elif change == "damaged state":
        state.write_text(state.read_text()[:-20])
    elif change == "old version":
        state.write_text(state.read_text().replace('"version":1', '"version":0'))
    else:
        state.unlink()
    with quality_resume.beside(cache):
        again = measure._parse_jsonl_for_quality(path)
    assert again["_parsed_from_offset"] == 0
    _same(again, measure._parse_jsonl_for_quality(path))


def _refresh(measure, path, seconds=None, max_bytes=None, **kwargs):
    from transcript_scan_bound import bounded
    with bounded(seconds, max_bytes):
        return measure.quality_cache(session_jsonl=str(path), session_id=path.stem, throttle_seconds=0,
                                     warn_threshold=70, quiet=True, **kwargs)


def test_a_refresh_reads_only_the_new_lines(measure, tmp_path):
    """The session never compacted. Before, its second refresh read all of it."""
    path = tmp_path / "s.jsonl"
    path.write_text("".join(json.dumps(row) + "\n" for row in _rows(7, 1500) if row.get("subtype") != "compact_boundary"))
    assert _refresh(measure, path, force=True) is not None
    with path.open("a") as stream:
        stream.write(json.dumps({"type": "user", "message": {"content": "go on"}}) + "\n")
    assert path.stat().st_size > 400_000
    assert _refresh(measure, path, max_bytes=100_000) is not None


def test_a_stopped_scan_is_not_lost(measure, monkeypatch, tmp_path):
    """A time limit shorter than the whole scan: each try gets further, then one lands."""
    import transcript_scan_bound
    path = tmp_path / "s.jsonl"
    path.write_text("".join(json.dumps(row) + "\n" for row in _rows(8, 2000)))
    real, lines, scores = transcript_scan_bound.check, [0], []
    from _measure import quality_checkpoint

    def stops_after_900_lines(bytes_read):
        lines[0] += 1
        if lines[0] > 900:
            raise transcript_scan_bound.ScanBudgetExceeded("deadline", bytes_read)
        real(bytes_read)
    monkeypatch.setattr(quality_checkpoint, "check", stops_after_900_lines)
    for _ in range(6):
        lines[0] = 0
        try:
            scores.append(measure.quality_cache(session_jsonl=str(path), session_id="s", force=True, quiet=True))
            break
        except transcript_scan_bound.ScanBudgetExceeded:
            pass
    assert scores and scores[0] is not None
    monkeypatch.setattr(quality_checkpoint, "check", real)
    for old in (tmp_path / "cache").iterdir():
        if old.is_file():
            old.unlink()
    assert measure.quality_cache(session_jsonl=str(path), session_id="s", force=True, quiet=True) == scores[0]


def test_old_state_files_are_cleaned_up(measure, tmp_path):
    from _measure import report_work
    folder = tmp_path / "old"
    folder.mkdir()
    state = folder / "quality-resume-0f6e3c1a.json"
    state.write_text("{}")
    os.utime(state, (1, 1))
    assert report_work.prune(folder, 7) == 1


def test_unused_results_are_found_without_walking_the_whole_session(measure):
    """Same answer as looking from the first message each time, in one pass."""
    class Counted(list):
        looked = 0

        def __getitem__(self, at):
            Counted.looked += 1
            return super().__getitem__(at)

        def __iter__(self):
            for row in super().__iter__():
                Counted.looked += 1
                yield row

    def from_the_first(results, messages):
        found = []
        for ridx, tool_id, size, _error in results:
            if size < 4000:
                continue
            used = False
            for midx, role, _length, substantive in messages:
                if midx > ridx and role == "assistant" and substantive:
                    used = True
                    break
                if midx > ridx + 10:
                    break
            if not used:
                found.append((tool_id, ridx, size))
        return found

    rnd = random.Random(5)
    for shuffled in (False, True):
        messages = [(rnd.randrange(3000), rnd.choice(["user", "assistant"]), 9, rnd.random() < 0.2) for _ in range(1500)]
        if not shuffled:
            messages.sort(key=lambda row: row[0])
        results = [(i * 3, f"t{i}", rnd.choice([10, 9000]), False) for i in range(1000)]
        Counted.looked = 0
        got = measure.detect_bloated_results({"tool_results": results, "messages": Counted(messages)})
        want = from_the_first(results, messages)
        assert want and got["bloated_results"] == want and got["count"] == len(want)
        assert shuffled or Counted.looked < 20_000  # from the first message: about 375,000
