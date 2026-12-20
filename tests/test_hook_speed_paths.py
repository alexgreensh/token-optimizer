"""Behavioral checks for shortcuts in the installed hook path."""
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills/token-optimizer/scripts"
sys.path.insert(0, str(SCRIPTS))


def test_hook_only_detaches_silent_codex_milestone(monkeypatch):
    import runpy
    from types import SimpleNamespace

    dispatcher = runpy.run_path(str(ROOT / "hooks/run.py"))
    background = dispatcher["_background_job"]
    monkeypatch.setitem(background.__globals__, "_remote_vm_env", lambda: False)
    script = "skills/token-optimizer/scripts/measure.py"
    host = SimpleNamespace(detect_runtime=lambda: "codex", is_cowork=lambda: False,
                           is_claude_code_cloud=lambda: False)
    milestone = ["checkpoint-trigger", "--milestone", "pre-fanout", "--quiet"]
    assert background(script, milestone, host) == (os.name == "posix")
    for trigger in ("auto", "stop-failure"):
        # Quiet captures can still emit a redaction warning to the host.
        assert not background(script, ["compact-capture", "--trigger", trigger, "--quiet"], host)
    host.detect_runtime = lambda: "claude"
    assert not background(script, milestone, host)


def test_hook_ancestor_snapshot_reads_only_parent_chain(tmp_path, monkeypatch):
    import process_identity

    for pid, parent in ((63, 42), (42, 1), (57, 42)):
        folder = tmp_path / str(pid)
        folder.mkdir()
        (folder / "stat").write_bytes(b"%d (tool (child)) S %d 0 0" % (pid, parent))
        (folder / "cmdline").write_bytes(b"tool\x00arg\x00")
    monkeypatch.setattr(sys, "platform", "linux")
    result = process_identity.ancestor_snapshot(63, tmp_path)
    assert result["parents"] == {63: 42, 42: 1}
    assert result["comms"][42] == "tool (child)"
    assert result["cmdlines"][63] == "tool arg"


def test_hook_refetch_output_matches_across_dispatch_modes(tmp_path):
    """Trace module execution in the launcher PID and compare a customized child."""
    config = tmp_path / ".claude/token-optimizer"
    config.mkdir(parents=True)
    (config / "config.json").write_text(json.dumps(
        {"v5_welcome_shown": True, "enterprise_consent_shown": True}))
    env = dict(HOME=str(tmp_path), PATH=os.environ["PATH"], CLAUDE_PLUGIN_ROOT=str(ROOT),
               USERPROFILE=str(tmp_path), TOKEN_OPTIMIZER_RUNTIME="claude",
               TOKEN_OPTIMIZER_SNAPSHOT_DIR=str(tmp_path / "snap"))
    if "SYSTEMROOT" in os.environ:
        env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
    entry = [str(ROOT / "hooks/run.py"), "skills/token-optimizer/scripts/refetch_guard.py", "--quiet"]
    payload = json.dumps(dict(session_id="session1", tool_name="mcp__fixture__lookup", tool_input={}))
    trace = """
import runpy, sys
def record(event, args):
    if event == 'exec' and args[0].co_filename.endswith('module_runner.py'):
        print('in launcher', file=sys.stderr)
sys.addaudithook(record)
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name='__main__')
"""
    direct = subprocess.run([sys.executable, "-X", "utf8", "-S", "-c", trace, *entry],
                            input=payload, text=True, env=env, cwd=tmp_path,
                            capture_output=True, check=True, timeout=15)
    if os.name == "posix":
        assert "in launcher" in direct.stderr
    (tmp_path / "sitecustomize.py").write_text(
        "import sys\nif sys.argv[0].endswith('module_runner.py'): print('in child', file=sys.stderr)\n")
    child = subprocess.run([sys.executable, "-X", "utf8", *entry], input=payload, text=True,
                           env=dict(env, PYTHONPATH=str(tmp_path)), cwd=tmp_path,
                           capture_output=True, check=True, timeout=15)
    assert "in child" in child.stderr
    assert json.loads(direct.stdout) == {"hookSpecificOutput": {"hookEventName": "PreToolUse"}}
    assert direct.stdout == child.stdout


def test_hook_archive_bound_matches_real_normalizer():
    import archive_result
    import hook_fastpath

    threshold = archive_result._ARCHIVE_THRESHOLD
    assert threshold == hook_fastpath.ARCHIVE_THRESHOLD
    for data in ("", "x" * (threshold - 1), {"stdout": "x", "content": "y"},
                 dict.fromkeys(("stdout", "stderr", "error", "text", "output", "result", "content"), "x")):
        assert hook_fastpath.below_archive_threshold({"tool_name": "Read", "tool_response": data})
        assert len(archive_result._tool_response_to_text(data)) < threshold
    for data in ("x" * threshold, {"stdout": "x" * (threshold - 5)}, {"content": ["a"]},
                 {"other": "x" * threshold}, {}):
        assert not hook_fastpath.below_archive_threshold({"tool_name": "Read", "tool_response": data})
    # Even a tiny response invalidates stale loop evidence.
    assert not hook_fastpath.below_archive_threshold({"tool_name": "mcp__fixture", "tool_response": "x"})


def test_hook_config_cache_reloads_atomic_replacement(monkeypatch, tmp_path):
    import plugin_env

    path = tmp_path / "config.json"
    path.write_text('{"value": 1}')
    monkeypatch.setenv("TOKEN_OPTIMIZER_HOOK_STARTED_WALL", "1")
    first = plugin_env._safe_load_json(path)
    assert first == {"value": 1}
    assert plugin_env._safe_load_json(path) is first
    new = tmp_path / "replacement"
    new.write_text('{"value": 2}')
    os.replace(new, path)
    assert plugin_env._safe_load_json(path) == {"value": 2}
    monkeypatch.delenv("TOKEN_OPTIMIZER_HOOK_STARTED_WALL")
    plugin_env._safe_load_json(path)["value"] = 3
    assert plugin_env._safe_load_json(path) == {"value": 2}


def test_hook_compaction_replays_input_if_work_pending(tmp_path, monkeypatch, capsys):
    import importlib.util
    import plugin_env

    # The consolidated runners bind their own stdin readers for the life of
    # the process. Exercise a fresh dispatcher's actual reader in isolation.
    spec = importlib.util.spec_from_file_location("hook_io", SCRIPTS / "hook_io.py")
    hook_io = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hook_io)
    monkeypatch.setattr(plugin_env, "resolve_snapshot_dir", lambda: tmp_path)
    payload = {"session_id": "session1", "trigger": "auto"}
    monkeypatch.setattr(hook_io, "_prefetched", None)
    monkeypatch.setattr(hook_io, "_read_payload", lambda *a, **kw: payload)
    args = ["dynamic-compact-instructions", "--quiet"]
    assert hook_io.empty_compaction("measure", args)
    assert capsys.readouterr().out == (
        "COMPACTION GUIDANCE: Preserve code changes, key decisions, and file paths. "
        "Discard intermediate attempts, explanations, and verbose tool output.\n")
    (tmp_path / "session-store/session1.spool").mkdir(parents=True)
    monkeypatch.setattr(hook_io, "_prefetched", None)
    assert not hook_io.empty_compaction("measure", args)
    assert not hook_io.empty_compaction("read_cache", ["--clear", "--quiet"])
    assert hook_io.read_stdin_hook_input() == payload
    assert capsys.readouterr().out == ""


def test_hook_activity_drains_once_and_edit_is_immediately_visible(tmp_path, monkeypatch):
    from _measure import session_store_spool
    import activity_tracker
    import session_store

    monkeypatch.setenv("TOKEN_OPTIMIZER_HOOK_STARTED_WALL", "1")
    store = session_store.SessionStore("fixture", snapshot_dir=tmp_path)
    try:
        activity_tracker.log_tool_use(store, "Grep")
        assert not store.db_path.exists()
        assert len(list((store._store_dir / "fixture.spool").glob("*.pending"))) == 1
        activity_tracker.log_tool_use(store, "Edit")
        assert store._conn is not None
        assert store._conn.execute("SELECT count(*) FROM activity_log WHERE tool_bucket='edit'").fetchone()[0] == 1
        session_store_spool.drain_for_read(store)
        session_store_spool.drain_for_read(store)
        rows = store._conn.execute("SELECT tool_name FROM activity_log ORDER BY timestamp").fetchall()
        assert [row[0] for row in rows] == ["Grep", "Edit"]
    finally:
        store.close()


@pytest.mark.parametrize("sid", ["session1", "rollout-2026-01-01-00000000-0000-4000-8000-000000000001"])
def test_hook_subagent_log_and_threshold(tmp_path, sid):
    home = tmp_path / ".codex"
    logs = home / "token-optimizer"
    logs.mkdir(parents=True)
    name = sid[-36:] if sid.startswith("rollout-") else sid
    path = logs / ("codex-subagents-" + name + ".jsonl")
    path.write_text('{"event": "start"}\n' * 7)
    env = dict(os.environ, HOME=str(tmp_path), CODEX_HOME=str(home),
               TOKEN_OPTIMIZER_RUNTIME="codex", TOKEN_OPTIMIZER_SNAPSHOT_DIR=str(tmp_path / "snap"))
    result = subprocess.run([sys.executable, "-S", str(SCRIPTS / "codex_hook_bridge.py"), "subagent-start"],
                            input=json.dumps({"session_id": sid}), text=True, env=env,
                            capture_output=True, check=True, timeout=10)
    assert len(path.read_text().splitlines()) == 8, result.stderr
    assert "8 subagents" in json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]


def test_rollout_tail_keeps_valid_records_across_blocks(monkeypatch, tmp_path):
    from _measure import checkpoint_direction as direction
    import codex_session

    monkeypatch.setattr(direction, "WINDOW_BYTES", 64)
    monkeypatch.setattr(direction, "BLOCK_BYTES", 7)
    path = tmp_path / "rollout.jsonl"
    path.write_bytes(b'{"id":0}\n' + b"x" * 80 + b'\n{"id":1}\nnull\n{broken}\n{"id":2}')
    calls = []

    def stream(source):
        calls.append(source)
        return codex_session._iter_json_records(source)

    def read(count, limit):
        return list(direction.rollout_tail(path, count, 64, limit, stream))

    expected = list(codex_session._iter_json_records(path))
    assert read(2, 1024) == expected[-2:]
    assert calls == []
    assert read(3, 1024) == expected
    assert read(2, 64) == expected[-2:]
    assert calls == [path, path]


def test_checkpoint_redaction_is_local_and_bounded(monkeypatch):
    from _measure import checkpoint_direction as direction

    monkeypatch.setattr(direction, "BLOCK_BYTES", 4)
    calls = []

    def redact(text):
        calls.append(text)
        return "redacted"

    apply = direction.reuse_redaction(redact)
    for text in ("a", "a", "b", "a", "large", "large"):
        assert apply(text) == "redacted"
    assert direction.reuse_redaction(redact)("a") == "redacted"
    assert calls == ["a", "b", "a", "large", "large", "a"]


def test_edit_defers_optional_modules_and_refuses_unredacted_storage(tmp_path):
    code = """
import sys
sys.path.insert(0, sys.argv[1])
import read_cache
assert 'structure_map' not in sys.modules
assert 'credential_patterns' not in sys.modules
sys.modules['credential_patterns'] = None
assert read_cache._redact_for_storage('sample') is None
"""
    subprocess.run([sys.executable, "-S", "-c", code, str(SCRIPTS)],
                   cwd=tmp_path, check=True, timeout=10)


def test_checkpoint_question_matching_preserves_unicode():
    import re
    from _measure.checkpoint_direction import has_question

    for text in ("", "done", "?", "toDo", "FIXME", "hack", "xxx", "FİXME", "ℍack", "ﬁxme", "🍋?"):
        assert has_question(text) == bool(re.search(r"\?|TODO|FIXME|HACK|XXX", text, re.I))


def test_quality_records_retain_offsets_and_multiplicity():
    from io import BytesIO
    from _measure.quality_checkpoint import records

    row = '{"value":"é"}\r\n'.encode()
    skipped = b"x" * 100 + b"\n{broken}\nnull\n"
    data = row + row + skipped + row.rstrip()
    expected = [(0, {"value": "é"}), (len(row), {"value": "é"}),
                (2 * len(row) + len(skipped), {"value": "é"})]
    assert [(pos, record) for pos, _, record in records(BytesIO(data), 32)] == expected


def test_adapter_recovery_python_matches_posix_lookup(tmp_path, monkeypatch):
    import shutil
    import adapter_bash_compress as adapter

    directory = tmp_path / "first"
    (directory / "python3").mkdir(parents=True)
    program = tmp_path / "python3"
    program.write_text("")
    for mode in (0o600, 0o700):
        program.chmod(mode)
        for path in ("", str(directory), os.pathsep.join((str(directory), str(tmp_path)))):
            monkeypatch.setenv("PATH", path)
            if os.name == "nt":
                assert adapter.build_command("cursor", "git status") is None
            else:
                assert adapter._python_available() == bool(shutil.which("python3"))
