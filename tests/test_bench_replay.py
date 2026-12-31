"""Offline replay controls. Never use a real session or its home directory."""

import json
import math
import os
from pathlib import Path
import subprocess
import sys

import pytest

from scripts import bench_replay as replay

TREE = Path(__file__).resolve().parents[1]
MCP = "mcp__custom__search"


def transcript(folder, calls):
    folder.mkdir()
    with (folder / "sensitive-name.jsonl").open("w", encoding="utf-8") as out:
        for i, (name, args, text) in enumerate(calls, 1):
            blocks = [
                {"type": "tool_use", "id": f"call{i}", "name": name, "input": args},
                {"type": "tool_result", "tool_use_id": f"call{i}", "content": text},
            ]
            for role, block in zip(("assistant", "user"), blocks):
                print(json.dumps({"type": role, "message": {"role": role, "content": [block]}}), file=out)
    return folder


def stub(root, lossy):
    """Only the archive content differs. Same length, final LF intact."""
    scripts = root / "skills/token-optimizer/scripts"
    scripts.mkdir(parents=True)
    (root / "hooks").mkdir()
    (scripts / "refetch_guard.py").write_text('print("{}")')
    (root / "hooks/posttooluse_runner.py").write_text(
        """import json, os, sys
from pathlib import Path
event = json.load(sys.stdin)
raw = event["tool_response"]
folder = Path(os.environ["TOKEN_OPTIMIZER_SNAPSHOT_DIR"]) / "tool-archive" / event["session_id"]
folder.mkdir(parents=True, exist_ok=True)
with (folder / "manifest.jsonl").open("a") as f:
    print(json.dumps({"tool_use_id": "key"}), file=f)
print(raw, file=sys.stderr)
print(json.dumps({"hookSpecificOutput": {"updatedMCPToolOutput": "measure.py expand key"}}))
""" + ('raw = "!" + raw[1:]\n' if lossy else '') +
        '(folder / "key.json").write_bytes(raw.encode())\n')
    (scripts / "measure.py").write_text(
        """import os, sys
from pathlib import Path
key = sys.argv[sys.argv.index("expand") + 1]
folder = Path(os.environ["TOKEN_OPTIMIZER_SNAPSHOT_DIR"]) / "tool-archive"
sys.stdout.buffer.write(next(folder.glob("*/" + key + ".json")).read_bytes())
""")
    return root


@pytest.mark.parametrize("lossy", [True, False], ids=["known-bad", "exact"])
def test_full_expand_bytes_and_signed_balance(tmp_path, capsys, lossy):
    raw = "private marker" + "x" * 311 + "終\r\n\n"
    folder = transcript(tmp_path / "logs", [(MCP, {}, raw)])
    result = replay.main([str(folder), "--old", str(stub(tmp_path / "old", False)),
                          "--new", str(stub(tmp_path / "new", lossy))])
    out, table = capsys.readouterr()
    assert "private marker" not in out + table and "sensitive-name" not in out + table
    assert "old" in table and "new" in table
    report = json.loads(out)
    assert result == int(lossy)
    assert report["total"]["old"]["failed"] == 0
    new = report["total"]["new"]
    assert new["checked"] == 1
    assert new["failed"] == int(lossy)
    assert new["failure_calls"] == ([[1, 1]] if lossy else [])
    assert new["raw_tokens"] == 101
    assert new["model_tokens"] == 7
    assert new["allowance"] == 288
    assert new["net_saved"] == -194


def test_latency_uses_event_ranks():
    assert replay.latency(range(20, 0, -1)) == {"events": 20, "p50_ms": 10, "p95_ms": 19}
    assert replay.latency([]) == {"events": 0, "p50_ms": None, "p95_ms": None}


def heavy(size):
    row = "custom tool result / widget / 12345\n"
    return (row * (size // len(row) + 1))[:size - 5] + "end\r\n"


def test_real_hooks_byte_oracle_and_denials(tmp_path):
    args = {"query": "user text"}
    raw = heavy(200_000)
    folder = transcript(tmp_path / "logs", [(MCP, args, [{"type": "text", "text": raw}])] * 3)
    runtime, events = replay.read_run(next(folder.iterdir()))
    home = tmp_path / "replayed"
    home.mkdir()
    stats, delivered = replay.run_tree(replay.Hooks(TREE, home, runtime), events, 1)
    # Independent pre-existing commands, in separate state, bypass the harness.
    oracle = tmp_path / "oracle"
    oracle.mkdir()
    scripts = TREE / "skills/token-optimizer/scripts"
    env = dict(HOME=str(oracle), USERPROFILE=str(oracle), PATH=os.environ["PATH"],
               TOKEN_OPTIMIZER_SNAPSHOT_DIR=str(oracle), TOKEN_OPTIMIZER_RUNTIME="claude")
    if os.name == "nt":
        env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
    expected = {}
    for i in range(1, 4):
        for pre in (True, False):
            event = dict(session_id="045b9650-e37a-42a4-8ad4-68ba4270c352", tool_name=MCP,
                         tool_input=args, tool_use_id=f"call{i}",
                         hook_event_name="PreToolUse" if pre else "PostToolUse")
            if not pre:
                event["tool_response"] = [{"type": "text", "text": raw}]
            script = scripts / ("refetch_guard.py" if pre else "archive_result.py")
            output = subprocess.run([sys.executable, "-B", str(script), "--quiet"], cwd=oracle, env=env,
                                    input=json.dumps(event).encode(), check=True, capture_output=True)
            reply = json.loads(output.stdout)["hookSpecificOutput"]
            if pre:
                assert "permissionDecision" not in reply  # the call always runs
            else:
                expected[i] = (reply["updatedMCPToolOutput"],)
    assert delivered == expected
    assert [text.startswith("[Same result") for text, in expected.values()] == [False, True, True]
    row = stats.report()
    assert (row["calls"], row["replacements"], row["identical_denials"], row["other_denials"]) == (3, 3, 0, 0)
    assert (row["identical_repeats"], row["checked"], row["redacted"], row["failed"]) == (2, 3, 0, 0)
    tokens = sum(math.ceil(len(text) / 3.3) for text, in expected.values())
    commands = [next(s.strip() for s in text.splitlines() if " expand " in s) for text, in expected.values()]
    reserve = sum(max(96, math.ceil(len(s) / 3.3) + 16) + 192 for s in commands)
    assert row["raw_tokens"] == 181821
    assert row["model_tokens"] == tokens
    assert row["allowance"] == reserve
    assert row["gross_saved"] == 181821 - tokens
    assert row["net_saved"] == 181821 - tokens - reserve
    for event, n in [("PreToolUse", 2), ("PostToolUse", 2)]:
        times = row["latency"][event]
        assert times["cold"]["events"] == 1
        assert times["warm"]["events"] == n
        assert times["warm"]["p95_ms"] >= times["warm"]["p50_ms"] > 0


def test_forced_deny_needs_same_args_and_bytes(tmp_path, capsys):
    raw = heavy(12000)
    folder = transcript(tmp_path / "logs", [(MCP, {}, raw)] * 2 + [
        (MCP, {}, raw[:-1] + "!"), (MCP, {"page": 2}, raw)])
    old, new = (stub(tmp_path / side, False) for side in ("old", "new"))
    for tree in (old, new):
        (tree / "hooks/posttooluse_runner.py").write_text('print("{}")')
    (new / "skills/token-optimizer/scripts/refetch_guard.py").write_text("""
import json, sys
if json.load(sys.stdin)["tool_use_id"] != "call1":
    print(json.dumps(dict(hookSpecificOutput=dict(
        permissionDecision="deny", permissionDecisionReason="stop", additionalContext="tip"))))
""")
    assert replay.main([str(folder), "--old", str(old), "--new", str(new)]) == 1
    total = json.loads(capsys.readouterr().out)["total"]
    assert total["changed_outputs"] == 3
    assert total["old"]["other_denials"] == total["old"]["identical_denials"] == 0
    assert total["new"]["identical_denials"] == 1
    assert total["new"]["other_denials"] == 2
    assert total["new"]["other_denial_calls"] == [[1, 3], [1, 4]]
    assert total["new"]["model_tokens"] == 3637 + 3 * (2 + 1)
    assert total["net_gain"] == 3 * (3637 - 3 - 288)


def test_real_live_read_bash_bursts(tmp_path, monkeypatch):
    sentinel = tmp_path / "do-not-execute"
    monkeypatch.setenv("TOKEN_OPTIMIZER_SNAPSHOT_DIR", str(sentinel))
    monkeypatch.setenv("CODEX_HOME", str(sentinel))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(sentinel))
    read = ("Read", {"file_path": "/Users/example/.claude/projects/never-read.txt"}, heavy(9000))
    listing = "".join(f"root/very/long/package/{i%2}/handlers/example {i}.py \n" for i in range(190))
    bash = ("Bash", {"command": "git ls-files"}, listing)
    live = [("mcp__playwright__browser_snapshot", {}, heavy(12000) + c) for c in "aab"]
    calls = [*live, read, read, bash, bash, ("Bash", {"command": f"touch {sentinel}"}, heavy(4000))]
    folder = transcript(tmp_path / "logs", calls)
    runtime, events = replay.read_run(next(folder.iterdir()))
    stats, outputs = replay.run_tree(replay.Hooks(TREE, tmp_path, runtime), events, 1)
    row = stats.report()
    assert not sentinel.exists()
    assert row["calls"] == 8 and row["other_denials"] == 0
    assert all("call the tool again for current state" in outputs[i][0] for i in (1, 2, 3))
    assert outputs[4][0] == heavy(9000)
    assert " expand " in outputs[6][0] and outputs[6][0] != listing
    assert outputs[8][0] == heavy(4000)
    assert row["checked"] >= 8 and row["failed"] == 0


def test_codex_and_claude_aggregate(tmp_path):
    folder = transcript(tmp_path / "exports", [(MCP, {}, heavy(4000))])
    more = folder / "2026/12/20"
    more.mkdir(parents=True)
    items = [
        dict(type="function_call", name="exec_command", call_id="cmd", arguments='{"cmd":"pwd"}'),
        dict(type="function_call", name=MCP, call_id="my_mcp", arguments="{}"),
        dict(type="function_call_output", call_id="my_mcp", output=heavy(12000)),
        dict(type="function_call_output", call_id="cmd", output=heavy(5000)),
        dict(type="custom_tool_call", name="apply_patch", call_id="edit", input="nothing"),
        dict(type="custom_tool_call_output", call_id="edit", output="OK"),
    ]
    path = more / "rollout-2026-12-20.jsonl"
    path.write_text("".join(json.dumps(dict(type="response_item", payload=i)) + "\n" for i in items))
    host, events = replay.read_run(path)
    assert host == "codex"
    assert [(start, c.number, c.name) for start, c in events] == [
        (True, 1, "Bash"), (True, 2, MCP), (False, 2, MCP), (False, 1, "Bash"),
        (True, 3, "apply_patch"), (False, 3, "apply_patch")]
    report = replay.compare(folder, TREE, TREE)
    assert len(report["runs"]) == 2
    assert [r["runtime"] for r in report["runs"]] == ["codex", "claude"]
    total = report["total"]
    assert total["net_gain"] == total["changed_outputs"] == 0
    for side in ("old", "new"):
        row = total[side]
        assert (row["calls"], row["replacements"], row["checked"], row["failed"]) == (4, 1, 2, 0)
        assert row["raw_tokens"] == 6367
        assert row["net_saved"] > 0
        for metric in ("calls", "raw_tokens", "model_tokens", "allowance", "net_saved", "checked"):
            assert row[metric] == sum(r[side][metric] for r in report["runs"])
        assert row["latency"]["PostToolUse"]["cold"]["events"] == 2
        assert row["latency"]["PostToolUse"]["warm"]["events"] == 2


@pytest.mark.parametrize("kind", ["empty", "unpaired", "bad-json", "hook-error"])
def test_no_vacuous_success_or_text_in_diagnostics(tmp_path, capsys, kind):
    folder = transcript(tmp_path / "logs", [(MCP, {}, "private marker")])
    log = next(folder.iterdir())
    tree = stub(tmp_path / "checkout", False)
    if kind == "empty":
        log.write_text('{"type":"session_meta"}\n')
    elif kind == "unpaired":
        log.write_text(log.read_text().splitlines()[0] + "\n")
    elif kind == "bad-json":
        log.write_text("private marker\n")
    else:
        (tree / "hooks/posttooluse_runner.py").write_text('raise RuntimeError("private marker")')
    rc = replay.main([str(folder), "--old", str(tree), "--new", str(tree)])
    out, err = capsys.readouterr()
    assert rc == 2 and "error" in json.loads(out)
    assert "private marker" not in out + err and "sensitive-name" not in out + err


@pytest.mark.parametrize("private", [".codex", ".claude/projects", ".claude/token-optimizer"])
def test_refuse_private_paths_before_listing(tmp_path, private):
    directory = tmp_path / private
    directory.mkdir(parents=True)
    with pytest.raises(ValueError, match="private path"):
        list(replay.exports(directory))
    if os.name == "posix":
        link = tmp_path / "alias"
        link.symlink_to(directory)
        with pytest.raises(ValueError, match="private path"):
            list(replay.exports(link))


def test_expand_checks_silent_archives_after_last_write(tmp_path):
    tree = stub(tmp_path / "checkout", False)
    script = tree / "hooks/posttooluse_runner.py"
    script.write_text(script.read_text().replace(
        'print(json.dumps({"hookSpecificOutput": {"updatedMCPToolOutput": "measure.py expand key"}}))',
        'print("{}")'))
    folder = transcript(tmp_path / "logs", [(MCP, {}, "first"), (MCP, {}, "later")])
    host, events = replay.read_run(next(folder.iterdir()))
    stats, _ = replay.run_tree(replay.Hooks(tree, tmp_path, host), events, 2)
    assert stats.counts["checked"] == 2
    assert stats.counts["failed"] == 1
    assert stats.report()["failure_calls"] == [[2, 1]]
    assert stats.counts["replacements"] == stats.counts["allowance"] == 0


def test_replacement_with_no_archive_is_a_failure(tmp_path):
    tree = stub(tmp_path / "tree", False)
    (tree / "hooks/posttooluse_runner.py").write_text(
        """print('{"hookSpecificOutput": {"updatedMCPToolOutput":"short"}}')""")
    folder = transcript(tmp_path / "logs", [(MCP, {}, "original")])
    host, events = replay.read_run(next(folder.iterdir()))
    stats, _ = replay.run_tree(replay.Hooks(tree, tmp_path, host), events, 1)
    assert stats.counts["failed"] == stats.counts["checked"] == 1
    assert stats.report()["failure_calls"] == [[1, 1]]


def test_missing_manifest_cannot_hide_silent_corruption(tmp_path):
    tree = stub(tmp_path / "tree", False)
    (tree / "hooks/posttooluse_runner.py").write_text("""
import json, os, sys
from pathlib import Path
e = json.load(sys.stdin)
folder = Path(os.environ["TOKEN_OPTIMIZER_SNAPSHOT_DIR"]) / "tool-archive" / e["session_id"]
folder.mkdir(parents=True)
(folder / (e["tool_use_id"] + ".json")).write_bytes(b"loss")
""")
    folder = transcript(tmp_path / "logs", [("Bash", {"command": "pwd"}, "full")])
    host, events = replay.read_run(next(folder.iterdir()))
    stats, _ = replay.run_tree(replay.Hooks(tree, tmp_path, host), events, 3)
    assert stats.report()["failure_calls"] == [[3, 1]]


def test_different_block_boundaries_are_not_identical(tmp_path):
    tree = stub(tmp_path / "tree", False)
    (tree / "hooks/posttooluse_runner.py").write_text('print("{}")')
    (tree / "skills/token-optimizer/scripts/refetch_guard.py").write_text("""
import json, sys
if json.load(sys.stdin)["tool_use_id"] == "call2":
    print('{"hookSpecificOutput":{"permissionDecision":"deny"}}')
""")
    folder = transcript(tmp_path / "logs", [
        (MCP, {}, [{"type": "text", "text": "a\nb"}]),
        (MCP, {}, [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}])])
    host, events = replay.read_run(next(folder.iterdir()))
    stats, _ = replay.run_tree(replay.Hooks(tree, tmp_path, host), events, 1)
    assert stats.report()["other_denial_calls"] == [[1, 2]]


def _replayed(tmp_path, calls, tree=TREE):
    folder = transcript(tmp_path / "logs", calls)
    runtime, events = replay.read_run(next(folder.iterdir()))
    # A hook that runs out of time says so and passes the answer on whole. Only such a run is repeated.
    for n in range(3):
        home = tmp_path / f"replayed{n}"
        home.mkdir()
        hooks = OnTime(tree, home, runtime)
        result = replay.run_tree(hooks, events, 1)
        if not hooks.late:
            break
    return result


class OnTime(replay.Hooks):
    late = False

    def invoke(self, *args, **kwargs):
        done = super().invoke(*args, **kwargs)
        self.late |= b"budget" in done.stderr
        return done


def test_polling_runs_every_call_and_points_identical_repeats(tmp_path):
    # A job polled until it finishes: two identical "running" answers, then "done".
    running, done = heavy(30_000), heavy(30_000)[:-9] + "finished\n"
    args = {"job": "42"}
    stats, delivered = _replayed(tmp_path, [(MCP, args, running), (MCP, args, running), (MCP, args, done)])
    row = stats.report()
    assert row["other_denials"] == row["identical_denials"] == 0
    assert row["identical_repeats"] == 1 and delivered[2][0].startswith("[Same result")
    assert len(delivered[2][0]) < len(delivered[1][0])          # the repeat still saves tokens
    assert delivered[3] == (done,)                              # the changed answer arrives whole
    assert row["checked"] >= 2 and row["redacted"] == row["failed"] == 0


def test_intended_secret_redaction_is_counted_apart_from_failures(tmp_path):
    secret = "password = " + "hunter2" + "FAKEvalue9"            # invented, joined at runtime
    stats, _ = _replayed(tmp_path, [(MCP, {"q": "cfg"}, heavy(20_000) + secret + "\n")])
    row = stats.report()
    assert (row["checked"], row["redacted"], row["failed"]) == (1, 1, 0)
