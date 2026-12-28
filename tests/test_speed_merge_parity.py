"""The quick hook routes must not lose what the full ones do (found while merging the two)."""
from __future__ import annotations

import hashlib
import json
import os
import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_step7_read_posttool_split import SCRIPTS, _run_fast, _setup  # noqa: E402

import hook_fastpath  # noqa: E402
import hook_posttool_fast  # noqa: E402
import hook_read_fast  # noqa: E402
import session_store  # noqa: E402
import visibility_rule  # noqa: E402

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX fast_dispatch path")

SID = "merge-parity"
TEXT = "".join(f"setting_{i} = value number {i} for the parser\n" for i in range(9))
READ = "skills/token-optimizer/scripts/read_cache.py"
POST = "hooks/posttooluse_runner.py"


def _read(world, path, response):
    home, proj, snap = world
    call = {"session_id": SID, "cwd": str(proj), "tool_name": "Read", "tool_use_id": "r1",
            "tool_input": {"file_path": str(path)}}
    _run_fast(READ, ["--quiet"], {**call, "hook_event_name": "PreToolUse"}, home, proj, snap)
    return _run_fast(POST, [], {**call, "hook_event_name": "PostToolUse", "tool_response": response}, home, proj, snap)


def _host_shape(path):
    return {"type": "text", "file": {"filePath": str(path), "content": TEXT, "numLines": 9, "startLine": 1, "totalLines": 9}}


@pytest.fixture()
def world(tmp_path):
    home, proj, snap = _setup(tmp_path)
    (proj / "notes.txt").write_text(TEXT, encoding="utf-8")
    return home, proj, snap


def _ledger(snap):
    return snap / "postcompact-reread" / (hashlib.sha256(SID.encode()).hexdigest() + ".json")


@pytest.mark.parametrize("script,args,event,kept", [
    ("hooks/precompact_runner.py", [], "PreCompact", True),
    (READ, ["--clear", "--quiet"], "PreCompact", True),
    (READ, ["--clear", "--quiet"], "CwdChanged", False),
])
def test_a_compaction_keeps_the_read_ranges_and_a_folder_change_does_not(world, script, args, event, kept):
    home, proj, snap = world
    path = proj / "notes.txt"
    _read(world, path, _host_shape(path))
    _run_fast(script, args, {"session_id": SID, "cwd": str(proj), "hook_event_name": event}, home, proj, snap)
    assert _ledger(snap).is_file() is kept
    if kept:
        assert len(json.loads(_ledger(snap).read_text())["files"]) == 1
    store = session_store.SessionStore(SID, snapshot_dir=snap)
    try:
        assert not store.get_file_entry(os.path.realpath(path))
    finally:
        store.close()


def test_a_session_with_kept_ranges_gets_the_full_reader(world, monkeypatch):
    home, proj, snap = world
    path = proj / "notes.txt"
    monkeypatch.setenv("TOKEN_OPTIMIZER_SNAPSHOT_DIR", str(snap))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / ".claude"))
    monkeypatch.chdir(proj)
    handed_over = []
    monkeypatch.setattr(hook_read_fast, "_delegate_to_read_cache", lambda payload, args: handed_over.append(payload) or 0)
    monkeypatch.setattr(hook_read_fast.hook_state_markers, "read_stdin_json",
                        lambda *_a: {"session_id": SID, "tool_name": "Read", "tool_use_id": "r2",
                                     "tool_input": {"file_path": str(path)}})
    hook_read_fast.handle_pretool_read(["--quiet"])
    assert not handed_over
    _ledger(snap).parent.mkdir(parents=True)
    _ledger(snap).write_text("{}")
    hook_read_fast.handle_pretool_read(["--quiet"])
    assert len(handed_over) == 1


@pytest.mark.parametrize("shape", ["host", "plain"])
def test_a_short_read_is_known_to_the_bash_repeat_check(world, shape):
    _home, proj, snap = world
    path = proj / "notes.txt"
    _read(world, path, _host_shape(path) if shape == "host" else TEXT)
    saved = "".join(p.read_text() for p in (snap / "carry-index").glob("*.json"))
    assert hashlib.sha256(str(path).encode()).hexdigest()[:16] in saved


def test_a_confirmed_read_has_the_same_size_on_both_routes(world):
    from token_estimate import estimate_file_tokens
    _home, proj, snap = world
    path = proj / "data.csv"
    text = "".join(f"{i},{i * 7919},{i * 104729}\n" for i in range(20))
    path.write_text(text, encoding="utf-8")
    _read(world, path, text)
    store = session_store.SessionStore(SID, snapshot_dir=snap)
    try:
        entry = store.get_file_entry(os.path.realpath(path))
    finally:
        store.close()
    assert entry["ranges_seen"] == [[0, 0]]
    assert entry["tokens_est"] == estimate_file_tokens(str(path), content=text)


@pytest.mark.parametrize("stdout,asked", [
    ("/etc/profile: line 7: nope: command not found\n", True),
    ("ok\n", False),
])
def test_a_short_startup_error_still_reaches_the_shell_noise_check(monkeypatch, tmp_path, stdout, asked):
    seen = []
    fake = types.SimpleNamespace(run_payload=lambda payload: seen.append(payload) or False)
    monkeypatch.setitem(sys.modules, "bash_compress_hook", fake)
    payload = {"tool_name": "Bash", "tool_use_id": "b1", "session_id": SID, "tool_input": {"command": ""},
               "tool_response": {"stdout": stdout, "stderr": ""}}
    hook_posttool_fast._handle_bash_posttool(str(tmp_path), SID, payload, 0, str(SCRIPTS.parents[2] / "hooks"))
    assert bool(seen) is asked


@pytest.mark.parametrize("change,copied", [
    ({}, True),
    ({"chars": 3}, False),                 # only a part was saved
    ({"folder": "another-session"}, False),  # left over from an earlier call in a warm process
    ({"stderr": "boom"}, False),           # the saved entry has no stderr
    ({"entry": None}, False),              # the output was replaced, nothing was saved
])
def test_only_a_whole_saved_output_counts_as_saved(tmp_path, monkeypatch, change, copied):
    folder = tmp_path / change.get("folder", SID)
    folder.mkdir()
    entry = folder / "content-key.json"
    entry.write_text(json.dumps({"original_chars": change.get("chars", 5), "protected": True, "tool_use_id": "x"}))
    fake = types.SimpleNamespace(
        _LAST_ARCHIVE_ENTRY=change.get("entry", entry), _safe_archive_key=lambda key: key,
        _atomic_write_json=lambda path, data: path.write_text(json.dumps(data)))
    monkeypatch.setitem(sys.modules, "archive_result", fake)
    payload = {"tool_use_id": "b1", "tool_response": {"stdout": "12345", "stderr": change.get("stderr", "")}}
    assert hook_fastpath.copy_saved_entry(payload, SID) is copied
    assert (folder / "b1.json").exists() is copied
    if copied:
        saved = json.loads((folder / "b1.json").read_text())
        assert "protected" not in saved and saved["tool_use_id"] == "b1"


@pytest.mark.parametrize("separator", ["\n", "\r\n", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e"])
def test_the_whole_text_check_sees_an_error_after_any_line_break(separator):
    missing = visibility_rule.find_missing_critical_lines(f"fine{separator}CONFLICT in a.py", "fine", strict_exception_only=True)
    assert [line for _n, line in missing] == ["CONFLICT in a.py"]
