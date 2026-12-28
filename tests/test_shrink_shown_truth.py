"""A shortened tool result may only leave out what the model really has, and must
say truthfully what it left out."""
from __future__ import annotations

import io
import json
import os
import re
import sqlite3
import sys
import time
import uuid
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "token-optimizer" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import archive_result  # noqa: E402
import archive_retention  # noqa: E402
import bash_compress  # noqa: E402
import bash_compress_hook as bch  # noqa: E402
import build_output_compress as boc  # noqa: E402
import compression_log  # noqa: E402
import hook_io  # noqa: E402
from _refusals import Refusals  # noqa: E402

LINES = [f"value_{i} = compute({i * 7}, 'some padding text here')" for i in range(1, 2001)]


class Host:
    """The Bash and archive hooks in process, against a private store."""

    def __init__(self, monkeypatch, tmp_path):
        self.mp, self.snap, self.calls = monkeypatch, tmp_path / "snap", 0
        self.sid = str(uuid.uuid4())  # Some guards keep one store per process.
        self.cwd = tmp_path / "repo"
        self.cwd.mkdir()
        self.transcript = tmp_path / "projects" / f"{self.sid}.jsonl"
        self.transcript.parent.mkdir()
        self.row({"type": "user", "message": {"role": "user", "content": "go"}})
        monkeypatch.setenv("TOKEN_OPTIMIZER_SNAPSHOT_DIR", str(self.snap))
        for name in ("TOKEN_OPTIMIZER_NO_UPDATED_TOOL_OUTPUT", "TOKEN_OPTIMIZER_HOLDOUT",
                     "TOKEN_OPTIMIZER_LARGE_OUTPUT", "TOKEN_OPTIMIZER_CARRY_SHRINK", "CLAUDE_SESSION_ID"):
            monkeypatch.delenv(name, raising=False)
        for module in (archive_result, compression_log):
            monkeypatch.setattr(module, "SNAPSHOT_DIR", self.snap)
            monkeypatch.setattr(module, "TRENDS_DB", self.snap / "trends.db")

    def row(self, row, path=None):
        with (path or self.transcript).open("a", encoding="utf-8") as out:
            out.write(json.dumps(row) + "\n")

    def _payload(self, tool, tool_input, response, agent):
        self.calls += 1
        self.tool_use_id = f"toolu_{self.calls:04d}"
        payload = {"session_id": self.sid, "cwd": str(self.cwd), "transcript_path": str(self.transcript),
                   "hook_event_name": "PostToolUse", "tool_name": tool, "tool_use_id": self.tool_use_id,
                   "tool_input": tool_input, "tool_response": response}
        if agent:
            payload["agent_id"] = agent
        return payload

    def _run(self, main, payload):
        out = io.StringIO()
        self.mp.setattr(hook_io, "read_stdin_hook_input", lambda *a, **k: dict(payload))
        self.mp.setattr(archive_result, "read_stdin_hook_input", lambda *a, **k: dict(payload))
        self.mp.setattr(sys, "stdout", out)
        main()
        return next((json.loads(line)["hookSpecificOutput"] for line in out.getvalue().splitlines()
                     if line.startswith("{") and "hookSpecificOutput" in line), {})

    def bash(self, command, stdout, agent=""):
        """What the model reads: the replacement, or None when the raw output stands."""
        response = {"stdout": stdout, "stderr": "", "interrupted": False, "isImage": False}
        found = self._run(bch.main, self._payload("Bash", {"command": command}, response, agent))
        shown = (found.get("updatedToolOutput") or {}).get("stdout")
        return None if shown == stdout else shown

    def mcp(self, text, agent=""):
        payload = self._payload("mcp__notes__search_items", {"query": "x"}, [{"type": "text", "text": text}], agent)
        return self._run(lambda: archive_result.archive_result(quiet=True), payload)["updatedMCPToolOutput"]


@pytest.fixture
def host(monkeypatch, tmp_path):
    return Host(monkeypatch, tmp_path)


def _text(lo, hi):
    return "\n".join(LINES[lo - 1:hi]) + "\n"


# --- the same MCP call from another agent ------------------------------------

def test_same_result_pointer_only_for_the_agent_that_saw_it(host):
    rows = "\n".join(f"row {i} name item-{i} note lorem ipsum dolor sit amet" for i in range(400))
    assert "row 0 name" in host.mcp(rows)
    for agent in ("agent-a1", "agent-b2"):
        assert "row 0 name" in host.mcp(rows, agent), agent
        assert "Same result as the previous" in host.mcp(rows, agent), agent
    # Other agents' calls in between do not cost the main conversation its own pointer.
    assert "Same result as the previous" in host.mcp(rows)


def test_archive_without_an_agent_field_proves_nothing(host):
    rows = "\n".join(f"row {i} name item-{i} note lorem ipsum dolor sit amet" for i in range(400))
    host.mcp(rows)
    manifest = next(host.snap.glob("tool-archive/*/manifest.jsonl"))
    entries = [json.loads(line) for line in manifest.read_text().splitlines()]
    for entry in entries:
        entry.pop("agent", None)
    manifest.write_text("".join(json.dumps(e) + "\n" for e in entries))
    assert "row 0 name" in host.mcp(rows)


# --- output the host itself cut ----------------------------------------------

def test_read_the_host_cut_to_a_stub_is_not_already_shown(host):
    whole = _text(1, 2000)
    assert len(whole) > bash_compress.CC_PERSISTED_OUTPUT_THRESHOLD_CHARS
    (host.cwd / "f.py").write_text(whole)
    assert host.bash("cat f.py", whole) is None
    assert host.bash("cat f.py", whole) is None
    assert host.bash("sed -n '1500,1700p' f.py", _text(1500, 1700)) is None
    # That one was short enough to be shown, so its repeat may be shortened.
    assert "already shown earlier" in host.bash("sed -n '1500,1700p' f.py", _text(1500, 1700))


def test_search_the_host_cut_to_a_stub_is_not_already_shown(host):
    hits = [f"src/module_{i // 40}.py:{i}:    result = handler_{i}(request, context)" for i in range(1, 1201)]
    big, small = "\n".join(hits) + "\n", "\n".join(hits[600:720]) + "\n"
    assert len(big) > bash_compress.CC_PERSISTED_OUTPUT_THRESHOLD_CHARS
    host.bash("grep -rn handler_ src | sort", big)
    assert "already shown" not in (host.bash("grep -rn handler_ src/some", small) or "")


def test_lines_cut_from_a_log_read_are_not_already_shown(host):
    log = [f"tests/test_mod.py::test_case_{i:03d} PASSED" for i in range(150)]
    text = "\n".join(["===== test session starts =====", "collected 150 items"] + log + ["done"]) + "\n"
    first = host.bash("sed -n '1,200p' run.log", text)
    assert first and "test_case_075" not in first, "the first read is expected to be shortened"
    assert "already shown earlier" not in (host.bash("sed -n '1,200p' run.log", text) or "")


# --- compaction far into the transcript ----------------------------------------

@pytest.mark.parametrize("megabytes", [0, 3])
def test_compaction_is_found_at_any_distance(host, megabytes):
    assert host.bash("sed -n '1,200p' f.py", _text(1, 200)) is None
    for _ in range(megabytes * 20):
        host.row({"type": "user", "message": {"role": "user", "content": "x" * 52_000}})
    host.row({"type": "system", "subtype": "compact_boundary", "uuid": "u1"})
    assert host.bash("sed -n '1,200p' f.py", _text(1, 200)) is None
    assert "already shown earlier" in host.bash("sed -n '1,200p' f.py", _text(1, 200))


def test_subagent_compaction_is_read_from_its_own_transcript(host):
    own = host.transcript.with_suffix("") / "subagents" / "agent-a1.jsonl"
    own.parent.mkdir(parents=True)
    host.row({"type": "user", "message": {"role": "user", "content": "task"}}, own)

    def read():
        return host.bash("sed -n '1,200p' f.py", _text(1, 200), agent="a1")
    assert read() is None
    assert "already shown earlier" in read()
    host.row({"type": "system", "subtype": "compact_boundary", "uuid": "u1"}, own)
    assert read() is None
    assert "already shown earlier" in read()
    own.rename(own.with_name("moved"))
    assert read() is None, "without its transcript a compaction cannot be ruled out"


def test_compaction_row_still_being_written_is_not_skipped(host):
    from carry_result_shrink import _compaction_epoch
    state = {}
    before = _compaction_epoch(str(host.transcript), state)
    row = json.dumps({"type": "system", "subtype": "compact_boundary", "uuid": "u1"})
    with host.transcript.open("a") as out:
        out.write(row[:30])
    assert _compaction_epoch(str(host.transcript), state) == before
    with host.transcript.open("a") as out:
        out.write(row[30:] + "\n")
    after = _compaction_epoch(str(host.transcript), state)
    assert after != before
    host.row({"type": "user", "message": {"role": "user", "content": "next"}})
    assert _compaction_epoch(str(host.transcript), state) == after


def test_unreadable_gap_or_other_transcript_forgets(host, monkeypatch, tmp_path):
    import shown_lines
    state = {}
    first = shown_lines.compaction_epoch(str(host.transcript), state)
    monkeypatch.setattr(shown_lines, "MAX_SCAN_BYTES", 100)
    host.row({"type": "user", "message": {"role": "user", "content": "x" * 500}})
    second = shown_lines.compaction_epoch(str(host.transcript), state)
    assert second != first
    other = tmp_path / "other.jsonl"
    other.write_text("{}\n")
    assert shown_lines.compaction_epoch(str(other), state) not in (first, second)


# --- line numbers in the notice ----------------------------------------------

def _notice(host, command, text):
    host.bash(command, text)
    return re.search(r"lines omitted \((.*?), already shown earlier\)", host.bash(command, text)).group(1)


@pytest.mark.parametrize("command,where", [
    ("sed -n '500,700p' f.py", "lines 503-697 unchanged in f.py"),
    ("cat f.py | sed -n '500,700p'", "lines 503-697 unchanged in f.py"),
    ("tail -n +500 f.py | head -201", "lines 503-697 unchanged in f.py"),
    ("head -700 f.py | tail -201", "lines 4-198 of this output, unchanged in f.py"),
    ("sed -n -e '500,700p' f.py", "lines 4-198 of this output, unchanged in f.py"),
])
@pytest.mark.parametrize("above", ["", "/etc/profile: line 5: /x/env: No such file\n/etc/profile: line 6: /y/env: No such file\n"])
def test_notice_gives_file_lines_only_when_certain(host, command, where, above):
    (host.cwd / "f.py").write_text(_text(1, 2000))
    got = _notice(host, command, above + _text(500, 700))
    if "of this output" in where:
        assert "of this output, unchanged in f.py" in got
        return
    # The first and last lines of a result stay, wherever the shell's own lines are.
    low, high = map(int, re.match(r"lines (\d+)-(\d+) unchanged in f\.py$", got).groups())
    assert 500 <= low <= 503 and high == 697
    shown = host.bash(command, above + _text(500, 700)).splitlines()
    assert LINES[low - 2] in shown and LINES[high] in shown
    assert not set(LINES[low - 1:high]) & set(shown)


def test_notice_claims_no_file_lines_the_file_does_not_have(host):
    (host.cwd / "f.py").write_text(_text(40, 2000))
    assert "of this output" in _notice(host, "sed -n '500,700p' f.py", _text(500, 700))


def test_leading_number_is_data_unless_the_command_adds_it(host):
    names = [f"customer record with a fairly long name number {i}" for i in range(200)]
    first = "\n".join(f"{1000 + i}\t{n}" for i, n in enumerate(names)) + "\n"
    second = "\n".join(f"{9000 + i}\t{n}" for i, n in enumerate(names)) + "\n"
    assert host.bash("cat ids.tsv", first) is None
    assert host.bash("cat ids.tsv", second) is None, "every id changed"
    assert host.bash("nl -ba names.txt", first) is None
    assert "already shown earlier" in host.bash("nl -ba names.txt", first)


# --- reports and rows that were asked for --------------------------------------

DOTS = "\n".join("." * 72 + f" [{min(100, (i + 1) * 4):3d}%]" for i in range(30)) + "\n"
DONE = "============ 2160 passed in 41.20s ============\n"
SLOW = ["============ slowest 5 durations ============"] + [
    f"{12.2 - i:5.2f}s call     tests/test_api.py::test_{i}" for i in range(5)]
COVERAGE = ["---------- coverage: platform darwin ----------", "Name          Stmts   Miss  Cover   Missing"] + [
    f"src/{n}.py     120     {i * 3}    {100 - i * 2}%   {i * 4 + 10}-{i * 5 + 20}"
    for i, n in enumerate("billing login search orders export images reports admin mail queue".split())
] + ["TOTAL          1200    135    89%"]


@pytest.mark.parametrize("command,report", [("pytest -q --durations=5", SLOW), ("pytest -q --cov=src", COVERAGE)])
def test_pytest_report_that_was_asked_for_stays(host, command, report):
    shown = host.bash(command, DOTS + "\n".join(report) + "\n" + DONE) or ""
    assert "2160 passed" in shown and "[  4%]" not in shown
    assert [line for line in report if line not in shown] == []
    assert "credential" not in shown


ISSUES = [f"#{100 + i}  {'abcdefgh'[i % 8] * 3} cannot log in from the {['home', 'admin'][i % 2]} page" for i in range(60)]


def test_numbered_script_rows_are_not_container_build_progress(host):
    text = "Open issues\n" + "\n".join(ISSUES) + "\ndone\n"
    shown = host.bash("python3 list_issues.py", text)
    assert shown is None or [row for row in ISSUES if row not in shown] == []


@pytest.mark.parametrize("command", ["docker build .", "make image"])
def test_container_build_progress_is_still_dropped(command):
    steps = ["#1 [internal] load build definition from Dockerfile"]
    steps += [f"#{i // 10 + 2} 0.{i:03d} fetching layer {i}" for i in range(200)] + ["Successfully built"]
    shown = boc.compress(command, "\n".join(steps))
    assert shown and "fetching layer 77" not in shown and "Successfully built" in shown


def test_distinct_rows_are_never_called_repetition(host):
    rows = [f"region-{i:03d} revenue {i * 7919 % 99991} margin {i * 37 % 90 - 30}%" for i in range(200)]
    shown = host.bash("python3 report.py", "\n\n\n".join(rows) + "\n")
    assert shown is None or [row for row in rows if row not in shown] == []


def test_long_run_of_build_steps_is_left_out_and_named_as_such():
    lines = [f"Downloading part-{i}.tgz" for i in range(100)] + [f"  CC      drivers/net/part_{i}.o" for i in range(300)]
    lines[150:150] = ["ratio of cached objects was 41 of 300"]
    shown = boc.compress("make -j8", "\n".join(lines + ["Kernel image is ready"]))
    assert "ratio of cached objects was 41 of 300" in shown and "Kernel image is ready" in shown
    count = int(re.search(r"\[(\d+) more lines \(lines \d+-\d+\), build steps left out\]", shown).group(1))
    assert count == sum(1 for line in lines if "  CC " in line and line not in shown.splitlines()) > 200


# --- saved copies ---------------------------------------------------------------

def _cleanup_after(host, hours):
    host.bash("terraform plan", "\n".join(f"aws_instance.w{i}: Refreshing state... [id=i-{i}]" for i in range(200)))
    saved = [p for p in (host.snap / "tool-archive" / host.sid).glob("*") if p.is_file()]
    assert saved
    old = time.time() - hours * 3600
    for path in saved + [host.snap / "tool-archive" / host.sid]:
        os.utime(path, (old, old))
    archive_retention.cleanup_old_archives(
        archive_roots_fn=lambda: [host.snap / "tool-archive"],
        lock_path_fn=lambda root, sid: root / f".{sid}.lock", sanitize_sid_fn=str)
    return all(p.exists() for p in saved)


@pytest.mark.parametrize("hours,kept", [(26, True), (6 * 24, True), (8 * 24, False)])
def test_saved_copy_outlives_a_conversation_left_for_days(host, monkeypatch, hours, kept):
    monkeypatch.delenv("TOKEN_OPTIMIZER_ARCHIVE_RETENTION_HOURS", raising=False)
    assert _cleanup_after(host, hours) is kept


# --- credit for a Bash result ------------------------------------------------------

PLAN = "\n".join(f"aws_instance.w{i}: Refreshing state... [id=i-{i}]" for i in range(400)) + "\nNo changes.\n"


def _counted(host):
    import compression_verify
    conn = sqlite3.connect(host.snap / "trends.db")
    try:
        compression_verify.reconcile(conn)
        logged = conn.execute("SELECT count(*) FROM compression_events").fetchone()[0]
        counted = conn.execute("SELECT count(*) FROM compression_events c WHERE 1=1"
                               + compression_verify.view_filter(conn, "c")).fetchone()[0]
        return logged, counted
    finally:
        conn.close()


@pytest.mark.parametrize("agent", ["", "agent-a1"])
@pytest.mark.parametrize("arrived,counted", [("short", 1), ("short+stderr", 1), ("raw", 0), ("nothing", 1)])
def test_bash_saving_counts_only_if_the_host_used_it(host, agent, arrived, counted):
    with Refusals() as refused:
        short = host.bash("terraform plan", PLAN, agent=agent)
    assert short and short != PLAN, str(refused)
    path = host.transcript
    if agent:
        path = host.transcript.with_suffix("") / "subagents" / f"{agent}.jsonl"
        path.parent.mkdir(parents=True)
    content = {"short": short.strip(), "short+stderr": short.strip() + "\nwarning: x", "raw": PLAN.strip()}.get(arrived)
    if content:
        host.row({"type": "user", "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": host.tool_use_id, "content": content}]}}, path)
    assert _counted(host) == (1, counted)
    assert _counted(host) == (1, counted), "judging twice changes nothing"


@pytest.mark.parametrize("used,counted", [(True, 1), (False, 0)])
def test_cut_of_startup_errors_is_checked_on_the_whole_result(host, used, counted):
    errors = "".join(f"/etc/profile: line {n}: /opt/toolchain/{n}/env: No such file or directory\n" for n in (50, 51))
    raw = errors + "".join(f"row {i} of a short listing\n" for i in range(8))
    assert host.bash("ls things", raw) is None
    short = host.bash("ls things", raw)
    assert short.startswith("[same shell startup errors")
    host.row({"type": "user", "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": host.tool_use_id, "content": (short if used else raw).strip()}]}})
    assert _counted(host) == (1, counted)


def test_host_stub_of_the_raw_output_counts_as_raw():
    from compression_verify import _digest, delivered_raw
    stub = "<persisted-output>\nOutput too large (100KB)."
    for original in (100_000, 30_000, 29_999):  # the host hands a hook at most 30,000 characters
        assert delivered_raw(stub, original, 5, _digest("short")) is True
    assert delivered_raw(stub, 10_000, 5, _digest("short")) is None
    assert delivered_raw("something else", 100_000, 5, _digest("short")) is None
