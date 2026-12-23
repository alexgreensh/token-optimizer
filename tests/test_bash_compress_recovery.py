"""Exercise recovery at the boundary where a hook can replace tool output."""
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "skills/token-optimizer/scripts"
sys.path.insert(0, str(SCRIPTS))

import archive_result
import bash_compress
import bash_compress_hook
import builtin_tool_compress as builtin
import visibility_rule


@pytest.fixture
def snapshots(tmp_path, monkeypatch):
    import thrash_guard
    monkeypatch.setenv("TOKEN_OPTIMIZER_SNAPSHOT_DIR", str(tmp_path))
    monkeypatch.setenv("CLAUDE_SESSION_ID", "unit-recovery")
    monkeypatch.setattr(archive_result, "SNAPSHOT_DIR", tmp_path)
    monkeypatch.setattr(archive_result, "TRENDS_DB", tmp_path / "trends.db")
    monkeypatch.setattr(thrash_guard, "check", lambda *args, **kwargs: "repeat")
    monkeypatch.setattr(bash_compress_hook, "_log_event", lambda *args, **kwargs: None)
    return tmp_path


def run_hook(command, response, capsys):
    bash_compress_hook._run({"tool_name": "Bash", "tool_input": {"command": command},
                             "tool_response": response})
    return json.loads(capsys.readouterr().out)["hookSpecificOutput"]


def test_builtin_tool_compress_skips_redacted_grep(snapshots, capsys):
    raw = "".join(f"src/services/{i % 3}.py:{i}:    " + "value " * 32 + "example-marker\n"
                  for i in range(76))

    def redact(text):
        return text.replace("example-marker", "[REDACTED]")

    safe = redact(raw)
    sid, key = "unit-recovery", "saved_grep"
    assert archive_result.archive_original(safe, sid, key, "Grep") == key
    events = []
    emitted = builtin.maybe_emit_builtin_replacement(
        tool_name="Grep", raw_response={"mode": "content", "content": raw, "numFiles": 3,
                                        "numMatches": 76, "filenames": []},
        safe_response=safe, hook_input={"tool_input": {}}, tool_use_id=key, raw_tool_use_id=key,
        session_id=sid, original_char_count=len(raw), char_count=len(safe), truncated=False,
        code_chars_per_token=3.3, trends_db=snapshots / "trends.db", redact_fn=redact,
        log_savings_event_fn=lambda *args, **kwargs: events.append(args), is_exempt_fn=None)
    assert not emitted
    assert not events and not capsys.readouterr().out


def test_visibility_rule_rejects_ambiguous_preview(snapshots, monkeypatch):
    import measure
    import plugin_env
    roots = [snapshots, snapshots / "sibling"]
    monkeypatch.setattr(plugin_env, "snapshot_dir_candidates", lambda: roots)
    monkeypatch.setattr(measure, "snapshot_dir_candidates", lambda: roots)
    raw = "".join(f"src/x.py:{i}:match_item_{i} = {i}\n" for i in range(100))
    command = "rg match_item src/"
    preview = bash_compress.compress(command, raw)

    def deliver():
        return visibility_rule.archived_preview(command, raw, preview,
                                                feature="bash_compress_pipeline", exit_code=0)

    assert deliver()
    saved, = (snapshots / "tool-archive" / "unit-recovery").glob("*.json")
    twin = roots[1] / saved.relative_to(snapshots)
    twin.parent.mkdir(parents=True)
    twin.write_bytes(saved.read_bytes())
    archives = [root / "tool-archive" for root in roots]
    assert measure._find_archive_entry(archives, saved.stem, "unit-recovery") is None
    assert measure._find_archive_entry(archives, saved.stem) is None
    assert deliver() is None


def test_bash_compress_exact_success_string(snapshots, capsys):
    raw = "Exit code 0\n\n   " + "".join(
        f"root/very/long/package/{i % 2}/handlers/example {i}.py \n" for i in range(90))
    result = run_hook("rg --files", raw, capsys)
    assert result["additionalContext"] == "repeat"
    for path in (snapshots / "tool-archive").rglob("*.json"):
        assert json.loads(path.read_text())["response"] == raw
    if "updatedToolOutput" in result:
        display = result["updatedToolOutput"]
        assert builtin.restore_search(display if isinstance(display, str) else display["stdout"]) == raw
    else:
        assert not list((snapshots / "tool-archive").rglob("*.json"))

    # Even when there is no empty line to force pass-through, both the
    # archive and the reversible listing must retain the entire host string.
    compact = raw.replace("\n\n", "\n", 1)
    result = run_hook("rg --files", compact, capsys)
    display = result["updatedToolOutput"]["stdout"]
    assert builtin.restore_search(display) == compact
    saved, = (snapshots / "tool-archive" / "unit-recovery").glob("*.json")
    assert visibility_rule.read_entry(saved)["response"] == compact


@pytest.mark.parametrize("prefix", ["Error: Exit code 7", "Exit code 7"])
def test_bash_compress_folded_failure_keeps_status(snapshots, capsys, prefix):
    raw = prefix + "\n" + "compilation in progress\n" * 110
    result = run_hook("make test", raw, capsys)
    output = result["updatedToolOutput"]
    assert output["stdout"].startswith(prefix + "\n")
    assert "109 more times" in output["stdout"]
    saved, = (snapshots / "tool-archive" / "unit-recovery").glob("*.json")
    assert visibility_rule.read_entry(saved)["response"] == raw
    assert output["exit_code"] == 7


def test_visibility_rule_pointer_session_scope(snapshots):
    from refetch_fingerprint import expand_command
    for sid in ("unit-recovery", "unrelated"):
        assert archive_result.archive_original("text", sid, "twin", "Grep") == "twin"
    expected = snapshots / "tool-archive" / "unit-recovery" / "twin.json"
    command = expand_command("twin")
    assert visibility_rule.delivery_entry(expected, command) is None
    assert visibility_rule.delivery_entry(expected, command + " --session unrelated") is None
    assert visibility_rule.delivery_entry(expected, command + " --session unit-recovery")["response"] == "text"
    # A timeout after seeing one copy cannot prove the absence of another.
    assert visibility_rule.find_entry([expected.parent.parent], "twin", deadline=0) is None


class Clocks:
    """time, where each look moves the wall and this thread's CPU clock by fixed steps."""

    def __init__(self, wall, cpu):
        self.steps, self.now = {"wall": wall, "cpu": cpu}, {"wall": 0.0, "cpu": 0.0}

    def _tick(self, name):
        self.now[name] += self.steps[name]
        return self.now[name]

    def monotonic(self):
        return self._tick("wall")

    def thread_time(self):
        return self._tick("cpu")


@pytest.mark.parametrize("wall, cpu, found", [
    (0.012, 0.0001, True),   # a starved process: 12 ms pass between two looks, the lookup itself is quick
    (0.0001, 0.012, False),  # a huge archive: the lookup's own work runs out
    (0.040, 0.0001, False),  # a hung disk: the ceiling still holds
])
def test_visibility_rule_lookup_counts_its_own_work_not_the_wait_for_a_busy_machine(snapshots, monkeypatch, wall, cpu, found):
    from refetch_fingerprint import expand_command
    assert archive_result.archive_original("text", "unit-recovery", "alone", "Grep") == "alone"
    for i in range(3):
        (snapshots / "tool-archive" / f"other-{i}").mkdir()
    expected = snapshots / "tool-archive" / "unit-recovery" / "alone.json"
    expand_command("alone")
    clocks = Clocks(wall, cpu)
    monkeypatch.setitem(sys.modules, "time", clocks)
    entry = visibility_rule.delivery_entry(expected, expand_command("alone"))
    assert (entry is not None) is found


@pytest.mark.parametrize("platform, steps, found", [
    ("win32", 1, True),    # a step of the coarse clock falls into a quick lookup
    ("win32", 2, False),   # two steps are more than 15 ms of real work
    ("darwin", 1, False),  # a fine clock means what it says
])
def test_one_step_of_the_windows_clock_does_not_use_up_the_lookup(snapshots, platform, steps, found):
    assert archive_result.archive_original("text", "unit-recovery", "alone", "Grep") == "alone"
    for i in range(3):
        (snapshots / "tool-archive" / f"other-{i}").mkdir()
    program = """
import sys, time
steps, real = int(sys.argv[2]), sys.platform
sys.path.insert(0, sys.argv[3])
sys.platform = sys.argv[1]
import visibility_rule
sys.platform = real
visibility_rule.LOOKUP_WALL_S = 60  # only the CPU clock is on trial
from pathlib import Path
from refetch_fingerprint import expand_command
command, looks = expand_command("alone"), []
def thread_time():  # the first look sets the budget, the steps fall in after the second
    looks.append(1)
    return 5.0 + (steps / 64 if len(looks) > 2 else 0)
time.thread_time = thread_time
print(visibility_rule.delivery_entry(Path(sys.argv[4]), command) is not None)
"""
    expected = snapshots / "tool-archive" / "unit-recovery" / "alone.json"
    ran = subprocess.run([sys.executable, "-c", program, platform, str(steps), str(SCRIPTS), str(expected)], env={**os.environ, "TOKEN_OPTIMIZER_SNAPSHOT_DIR": str(snapshots)},
                         capture_output=True, text=True, timeout=30)
    assert ran.stdout.strip() == str(found), ran.stderr


def test_bash_compress_colored_patch_stays_exact():
    raw = ("\033[1mdiff --git a/a b/a\033[0m\n\033[36m@@ -0,0 +1,120 @@\033[0m\n"
           + "\033[32m+added line\033[0m\n" * 120)
    assert bash_compress.compress("tail -n +1 review.patch", raw) == raw


@pytest.mark.parametrize("command", [
    "kubectl get pods --watch=true", "kubectl get pods --watch-only=true",
    "kubectl get pods -w=true", "kubectl get pods -Aw", "kubectl logs -f=true pod",
    "tail --follow=descriptor log", "docker logs --follow=true worker", "journalctl -fu worker",
    "gh pr checks --watch", "jest --watchAll", "tsc -w",
])
def test_bash_compress_watch_inherits_streams(monkeypatch, command):
    calls = []

    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, b"", b"")

    argv = command.split()
    monkeypatch.setattr(bash_compress.subprocess, "run", run)
    monkeypatch.setattr(sys, "argv", ["bash_compress.py"] + argv)
    with pytest.raises(SystemExit) as exit_info:
        bash_compress.main()
    assert exit_info.value.code == 0
    assert len(calls) == 1
    child, kwargs = calls[0]
    assert child == argv
    assert not kwargs.get("capture_output")
    # Our own streams, by number: Windows hands over none that the call leaves out.
    assert kwargs.get("stdout") == sys.stdout.fileno() and kwargs.get("stderr") == sys.stderr.fileno()


@pytest.mark.parametrize("args", [["ls"], ["tail", "-f", "log"]])
def test_bash_compress_sigterm_status(monkeypatch, args):
    monkeypatch.setattr(sys, "argv", ["bash_compress.py"] + args)
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(args, -15, b"", b""))
    with pytest.raises(SystemExit) as exit_info:
        bash_compress.main()
    assert exit_info.value.code == 143


def test_visibility_rule_busy_archive_never_waits(snapshots, monkeypatch):
    import hook_runtime
    sleeps = []
    monkeypatch.setattr(hook_runtime.LeaseLock, "_try_create", lambda self: False)
    monkeypatch.setattr(hook_runtime.LeaseLock, "_reclaim_if_expired", lambda self: False)
    monkeypatch.setattr(hook_runtime.time, "sleep", sleeps.append)
    monkeypatch.setattr(hook_runtime.time, "monotonic", lambda: sum(sleeps))
    assert archive_result.archive_original("full response", "unit-recovery", "key", "Bash") is None
    assert sleeps == []


@pytest.mark.parametrize("path", ["src/main.py", "src/one:two.py"])
def test_visibility_rule_counts_only_hidden_matches(path):
    rows = [f"{path}:{i}:match_item_{i} = {i}" for i in range(1, 101)]
    rows[49] += " HTTP 503"
    display = bash_compress.compress("rg match_item src/", "\n".join(rows))
    assert rows[49] in display.splitlines()
    assert f"96 more matches in {path}" in display
    assert "lines 4-49, lines 51-100" in display


def test_expand_search_rejects_stale_tail(snapshots):
    first = "x" * 10000
    key = "stale_tail"
    assert archive_result.archive_original(first + "changed", "unit-recovery", key, "Bash") == key
    row = {"tool_use_id": key, "output_hash": hashlib.sha256(first.encode()).hexdigest()[:16]}
    assert not visibility_rule.index_matches([snapshots / "tool-archive"], "unit-recovery", row)
    row["output_hash"] = hashlib.sha256((first + "changed").encode()).hexdigest()[:16]
    assert visibility_rule.index_matches([snapshots / "tool-archive"], "unit-recovery", row)


def test_expand_search_legacy_tail_needs_complete_index(snapshots, capsys, monkeypatch):
    import measure
    import session_store
    monkeypatch.setattr(session_store, "SNAPSHOT_DIR", snapshots)
    sid, key = "unit-recovery", "legacy"
    first = "x" * 10000
    text = first + " searchmarker"
    prefix = hashlib.sha256(first.encode()).hexdigest()[:16]
    store = session_store.SessionStore(sid, snapshot_dir=snapshots)
    try:
        store.insert_tool_output(key, "Bash", "bash", "rg", prefix, len(text), 10, output_text=text)
        assert store.indexed_output_matches(key, text)
    finally:
        store.close()
    assert archive_result.archive_original(text, sid, key, "Bash") == key
    measure.expand_search("searchmarker", session_id=sid)
    assert "  legacy" in capsys.readouterr().out.splitlines()
    # Protected recovery keys are immutable against same-ID overwrites; simulate
    # a legacy archive body mismatch directly on disk to test stale-index rejection.
    assert archive_result.archive_original(first + " othermarker", sid, key, "Bash") is None
    entry_path = snapshots / "tool-archive" / sid / f"{key}.json"
    entry_path.write_text(json.dumps({
        "tool_name": "Bash", "tool_use_id": key, "chars": len(first) + len(" othermarker"),
        "truncated": False, "response": first + " othermarker",
    }), encoding="utf-8")
    measure.expand_search("searchmarker", session_id=sid)
    assert "No results found" in capsys.readouterr().out


@pytest.mark.parametrize("like", [False, True])
def test_expand_search_limits_after_pruning(snapshots, capsys, monkeypatch, like):
    import measure
    import session_store
    from session_store import SessionStore
    monkeypatch.setattr(session_store, "SNAPSHOT_DIR", snapshots)
    sid = "unit-recovery"
    store = SessionStore(sid, snapshot_dir=snapshots)
    raw = "searchmarker " * 5
    digest = hashlib.sha256(raw.encode()).hexdigest()
    if like:
        monkeypatch.setattr(SessionStore, "_fts5_available", False)
    try:
        for key in ("one", "two", "three"):
            store.insert_tool_output(key, "Bash", "bash", "rg", digest, len(raw), 10, output_text=raw)
        ranked = store.search_tool_outputs("searchmarker")
        assert len(ranked) == 3
        for row in ranked[1:]:
            key = row["tool_use_id"]
            assert archive_result.archive_original(raw, sid, key, "Bash") == key
    finally:
        store.close()
    monkeypatch.setattr(measure, "snapshot_dir_candidates", lambda: [snapshots])
    measure.expand_search("searchmarker", session_id=sid, limit=1)
    output = capsys.readouterr().out.splitlines()
    assert "  " + ranked[1]["tool_use_id"] in output
    assert "  " + ranked[2]["tool_use_id"] not in output
