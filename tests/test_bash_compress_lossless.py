"""Regression cases for failure visibility and exact search delivery."""
import json
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "skills/token-optimizer/scripts"
sys.path.insert(0, str(SCRIPTS))

import builtin_tool_compress as builtin
import bash_compress
import bash_compress_hook
import visibility_rule


@pytest.mark.parametrize("line", [
    "errors=0 failed=3",
    "2026-12-20T11:10:00Z worker[42] Killed",
    "GET /health HTTP/1.1 503 Service Unavailable",
    "proxy: 403 Forbidden",
])
def test_failure_evidence_survives(line):
    assert visibility_rule.is_error_or_failure_line(line)
    raw = "\n".join([f"task {i} finished" for i in range(70)] + [line] +
                    [f"task {i} queued" for i in range(70)])
    assert line in visibility_rule.compress_generic_exact(raw).splitlines()


def test_grep_repeated_body_keeps_late_match_and_order():
    body = "    " + "x " * 115 + "rate * principal  "
    hits = [f"src/services/module_{i % 3}.py:{i + 1}:{body}" for i in range(75)]
    raw = "\n".join(hits + hits[:1]) + "\n"
    compressed = builtin.compress_grep_content(raw, num_files=3, num_matches=76)
    assert compressed and body in compressed
    assert len(compressed) < len(raw) // 4
    from builtin_tool_compress import restore_search
    assert restore_search(compressed) == raw


@pytest.mark.parametrize("command", [
    "git status --porcelain=v2", "git status -bs", "git -C repo status -z",
    "git ls-tree -r HEAD", "git ls-files -s", "git show HEAD:rules.py",
    "git diff --cached", "cd repo && git diff | cat", "gh pr diff 42",
])
def test_git_inspection_stays_intact(command):
    if "ls-tree" in command or "ls-files" in command:
        rows = [f"100644 blob {i:040x}\tsrc/services/handlers/file_{i}.py" for i in range(90)]
        rows[44] = rows[44].replace("100644", "100755")
    elif "status" in command:
        rows = [f" M src/services/handlers/file_{i}.py" for i in range(90)]
        rows[44] = "UU src/services/handlers/file_44.py"
    else:
        rows = [f"def handler_{i}(): return calculate_value({i})" for i in range(90)]
        if "diff" in command:
            rows = ["diff --git a/test.py b/test.py", "@@ -1,0 +1,90 @@"] + ["+" + row for row in rows]
    raw = "\n".join(rows) + "\n"
    assert bash_compress.compress(command, raw) == raw


@pytest.mark.parametrize("command", ["git ls-files", "rg --files", "grep -rl pattern src/"])
def test_bash_compress_file_list_exact(command):
    paths = [f" root/folder {i % 2}/long_path/packages/modules/file {i}.py " for i in range(90)]
    raw = "\n".join(paths + paths[:1]) + "\n"
    display = bash_compress.compress(command, raw)
    assert len(display) < len(raw) * .6
    from builtin_tool_compress import restore_search
    assert restore_search(display) == raw


def test_build_failure_stays_intact(monkeypatch, tmp_path, capsys):
    import archive_result
    import thrash_guard
    monkeypatch.setattr(archive_result, "SNAPSHOT_DIR", tmp_path)
    monkeypatch.setenv("CLAUDE_SESSION_ID", "unit-test-failed")
    monkeypatch.setattr(thrash_guard, "check", lambda *a, **kw: "repeat")
    raw = "".join(f"   Compiling module_{i} v0.1.0\n" for i in range(130))
    for response in ({"stdout": raw, "exit_code": 1}, "Exit code 1\nshort", "Error: Exit code 1\nshort"):
        bash_compress_hook._run({"tool_name": "Bash", "tool_input": {"command": "cargo build"},
                                 "tool_response": response})
        result = json.loads(capsys.readouterr().out)["hookSpecificOutput"]
        assert result["additionalContext"] == "repeat"
        assert "updatedToolOutput" not in result


def test_quality_archive_refuses_duplicate_key_and_supports_exact_short_session(tmp_path):
    import measure
    for sid in ("s", "session-two"):
        folder = tmp_path / sid
        folder.mkdir()
        (folder / "duplicate.json").write_text(json.dumps({"response": sid}))
    assert measure._find_archive_entry([tmp_path], "duplicate") is None
    assert measure._find_archive_entry([tmp_path], "duplicate", "s") == tmp_path / "s/duplicate.json"
    assert measure._find_archive_entry([tmp_path], "duplicate", "../session-two") is None
    assert not visibility_rule.valid_session("-session-two")
    assert measure._find_archive_entry([tmp_path], "-duplicate", "s") is None


@pytest.mark.parametrize("mode", ["count", "files_with_matches", "Glob"])
def test_search_order_counts_and_whitespace_survive_final_display(mode):
    paths = [f"  source tree/components/module {i % 3}/handlers/name {i}.py " for i in range(95)]
    paths.insert(51, paths[20])
    original = {"numFiles": len(paths), "filenames": paths, "durationMs": 1, "truncated": False}
    if mode != "Glob":
        original["mode"] = mode
    if mode == "count":
        original["content"] = "\n".join(f"{path}:{i:04}" for i, path in enumerate(paths)) + "\n"
    text = original.get("content", "\n".join(paths))
    built = builtin.build_builtin_updated_output(
        "Glob" if mode == "Glob" else "Grep", original, text, {}, "snapshot_id", None, len(text), len(text))
    assert built
    updated, before, after = built
    assert after < .75 * before
    assert updated["numFiles"] == len(paths)
    if mode == "count":
        assert builtin.restore_search(updated["content"]) == text
    else:
        assert builtin.restore_search("\n".join(updated["filenames"])).split("\n") == paths


def test_bash_compress_keeps_unique_prose_and_folds_only_repetitions():
    text = "".join(f"Observation {i} needs a separate decision by the project team.\n" for i in range(150))
    assert bash_compress.compress("uniq findings.txt", text) == text
    raw = ("A common line of prose.\n" * 110 + "Finding that cannot be inferred.\n"
           + "A common line of prose.\n" * 110)
    preview = bash_compress.compress("uniq findings.txt", raw)
    assert "Finding that cannot be inferred.\n" in preview
    assert preview.count("109 more times") == 2
    assert len(preview) < len(raw) / 10


def test_visibility_rejects_prefix_and_substring_matches():
    line = "errors=0 failed=3"
    assert visibility_rule.find_missing_critical_lines(line, "other " + line) == [(1, line)]
    assert not visibility_rule.is_error_or_failure_line("errors=0 failed=0")


def test_quality_archive_corrupt_or_stale_snapshot_rejected(tmp_path):
    path = tmp_path / "short" / "key.json"
    path.parent.mkdir()
    for record in ({"response": "wrong", "tool_use_id": "other"},
                   {"response": "wrong", "response_sha256": "0000"},
                   {"response": "wrong", "chars": 999}, {"response": ["wrong"]}):
        path.write_text(json.dumps(record))
        with pytest.raises(ValueError):
            visibility_rule.read_entry(path)
        assert not visibility_rule.index_matches([tmp_path], "short", {"tool_use_id": "key"})


def test_bash_compress_corrupt_write_never_emits(monkeypatch, tmp_path, capsys):
    import archive_result
    monkeypatch.setenv("TOKEN_OPTIMIZER_SNAPSHOT_DIR", str(tmp_path))
    monkeypatch.setattr(archive_result, "SNAPSHOT_DIR", tmp_path)
    monkeypatch.setenv("CLAUDE_SESSION_ID", "unit-test-corrupt")
    monkeypatch.setattr(bash_compress_hook, "_log_event", lambda *a, **kw: None)
    corrupt = False

    def bad_write(content, sid, key, name):
        folder = archive_result._archive_dir_for_session(sid)
        folder.mkdir(parents=True, exist_ok=True)
        response = "other" if corrupt else content
        (folder / (key + ".json")).write_text(json.dumps({
            "response": response, "tool_use_id": key, "tool_name": name}))
        return key
    monkeypatch.setattr(archive_result, "archive_original", bad_write)
    raw = "".join(f"   Compiling module_{i} v0.1.0\n" for i in range(130))
    assert bash_compress_hook._try_build_output_compress("cargo build", raw)
    corrupt = True
    assert bash_compress_hook._try_build_output_compress("cargo build", raw) is None
    assert list(tmp_path.rglob("*.json"))
    assert not capsys.readouterr().out


def test_bash_compress_cli_preserves_failure_bytes_and_streams(monkeypatch, capsysbinary):
    import subprocess
    result = subprocess.CompletedProcess([], 7, b"partial\r\n\xff\n", b"diagnostic\r\n")
    monkeypatch.setattr(bash_compress.subprocess, "run", lambda *a, **kw: result)
    monkeypatch.setattr(sys, "argv", ["bash_compress.py", "ls", "-l"])
    with pytest.raises(SystemExit) as exit_info:
        bash_compress.main()
    assert exit_info.value.code == 7
    captured = capsysbinary.readouterr()
    assert captured.out == result.stdout
    assert captured.err == result.stderr


def test_bash_compress_diff_skips_opt_in_fallback(monkeypatch, capsys):
    import thrash_guard
    monkeypatch.setattr(thrash_guard, "check", lambda *a, **kw: None)
    monkeypatch.setenv("TOKEN_OPTIMIZER_LARGE_OUTPUT", "1")
    raw = "diff --git a/a b/a\n@@ -1 +1 @@\n" + "+added line\n" * 1800
    bash_compress_hook._run({"tool_name": "Bash", "tool_input": {"command": "cd repo; git diff"},
                             "tool_response": {"stdout": raw}})
    assert capsys.readouterr().out == ""


def test_grep_bounded_snapshot_costs_and_exact_archive(monkeypatch, tmp_path, capsys):
    import archive_result
    import measure
    from token_estimate import estimate_tokens
    sid = "s"
    key = "grep_saved"
    text = "".join(f"long/path/handlers/handler.py:{i}:    " + "value " * 28 +
                   "rate * principal\n" for i in range(75))
    data = {"mode": "content", "content": text, "numFiles": 1, "filenames": []}
    db = tmp_path / "trends.db"
    monkeypatch.setenv("TOKEN_OPTIMIZER_SNAPSHOT_DIR", str(tmp_path))
    monkeypatch.setattr(archive_result, "SNAPSHOT_DIR", tmp_path)
    monkeypatch.setattr(measure, "TRENDS_DB", db)
    monkeypatch.setattr(measure, "snapshot_dir_candidates", lambda: [tmp_path])
    events = []
    def record(event, tokens, **kwargs):
        events.append((event, tokens, kwargs.get("detail")))
    monkeypatch.setattr(measure, "_log_savings_event", record)
    kwargs = dict(tool_name="Grep", raw_response=data, safe_response=text, hook_input={"tool_input": {}},
                  tool_use_id=key, raw_tool_use_id=key, session_id=sid, original_char_count=len(text),
                  char_count=len(text), truncated=False, code_chars_per_token=3.3, trends_db=db,
                  log_savings_event_fn=record, is_exempt_fn=None)
    assert not builtin.maybe_emit_builtin_replacement(**kwargs)
    assert not events and not capsys.readouterr().out
    assert archive_result.archive_original(text, sid, key, "Grep") == key
    assert builtin.maybe_emit_builtin_replacement(**kwargs)
    display = json.loads(capsys.readouterr().out)["hookSpecificOutput"]["updatedToolOutput"]["content"]
    assert "expand grep_saved --session s" in display and "--lines A:B" in display
    assert builtin.restore_search(display) == text
    assert events[0][0:2] == ("builtin_grep", estimate_tokens(text) - estimate_tokens(display))
    measure.expand_archived(key, session_id=sid, window_flags={"lines": "38:38"})
    window = capsys.readouterr().out
    assert text.splitlines()[37] in window and text.splitlines()[36] not in window
    costs = [tokens for kind, tokens, detail in events if kind == "tool_archive_reexpand" or "navigation" in detail]
    assert sum(costs) == estimate_tokens(window)
    assert events[0][1] > sum(costs)


@pytest.mark.parametrize("command", ["rg --files", "git ls-files", "grep -rl mark src"])
def test_bash_compress_listing_hook_preserves_order(monkeypatch, tmp_path, capsys, command):
    import archive_result
    import thrash_guard
    monkeypatch.setenv("TOKEN_OPTIMIZER_SNAPSHOT_DIR", str(tmp_path))
    monkeypatch.setenv("CLAUDE_SESSION_ID", "unit-listings")
    monkeypatch.setattr(archive_result, "SNAPSHOT_DIR", tmp_path)
    monkeypatch.setattr(thrash_guard, "check", lambda *a, **kw: "repeat nudge")
    delivered = []
    def record(command, raw, compressed, feature):
        delivered.append(compressed)
    monkeypatch.setattr(bash_compress_hook, "_log_event", record)
    raw = "".join(f"root/very/long/package/{i%2}/handlers/example {i}.py \n" for i in range(90))
    response = {"stdout": raw, "stderr": "", "exit_code": 0, "durationMs": 25}
    bash_compress_hook._run({"tool_name": "Bash", "tool_input": {"command": command},
                             "tool_response": response})
    result = json.loads(capsys.readouterr().out)["hookSpecificOutput"]
    display = result["updatedToolOutput"]["stdout"]
    assert result["updatedToolOutput"] == dict(response, stdout=display)
    assert result["additionalContext"] == "repeat nudge"
    assert delivered == [display + "\nrepeat nudge"]
    assert " expand " in display
    import hashlib
    from runtime_env import detect_runtime
    identity = "\0".join((detect_runtime(), "unit-listings", command, raw))
    key = hashlib.sha256(identity.encode()).hexdigest()[:16]
    assert f" expand {key}\n]" in display
    saved = visibility_rule.find_entry([tmp_path / "tool-archive"], key, "unit-listings")
    assert visibility_rule.read_entry(saved)["response"] == raw
    assert len(display) < len(raw)
    assert builtin.restore_search(display) == raw
