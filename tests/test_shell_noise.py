"""Repeated shell startup errors are shown once per context, then named in one line.

Every result goes through the real hook entry point. All text here is synthetic.
"""
import contextlib
import hashlib
import io
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "skills" / "token-optimizer" / "scripts"
sys.path.insert(0, str(SCRIPTS))
import bash_compress_hook as hook  # noqa: E402
import shell_noise  # noqa: E402

BODY = "alpha\nbeta  \n\tgamma\n"
BUILD = json.loads((SCRIPTS / "fixtures" / "carry_block_shrink.json").read_text(encoding="utf-8"))[0]
BOUNDARY = json.dumps({"type": "system", "subtype": "compact_boundary", "uuid": "b1"}) + "\n"


class World:
    def __init__(self, root, monkeypatch):
        self.root, self.home, self.count = root, root / "home", 0
        self.snap = root / "snap"
        self.home.mkdir()
        for key in list(os.environ):
            if key.startswith(("TOKEN_OPTIMIZER", "CLAUDE")):
                monkeypatch.delenv(key)
        monkeypatch.setenv("HOME", str(self.home))
        monkeypatch.setenv("USERPROFILE", str(self.home))
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(self.home / ".claude"))
        monkeypatch.setenv("TOKEN_OPTIMIZER_SNAPSHOT_DIR", str(self.snap))
        monkeypatch.setattr(shell_noise, "_home", lambda: "/home/u")
        self.transcript = root / "session.jsonl"
        self.transcript.write_text('{"type":"user"}\n')
        self.session = "s-%s" % hashlib.sha1(str(root).encode()).hexdigest()[:12]

    def noise(self, *lines, name=".bash_profile"):
        return "".join("/home/u/%s: line %d: /opt/tool/env: No such file or directory\n"
                       % (name, n) for n in lines or (50, 51))

    def payload(self, stdout, command=None, **extra):
        self.count += 1
        command = command or "./step%d" % self.count  # distinct: the repeat guard stays quiet
        response = {"stdout": stdout, "stderr": "", "interrupted": False, "isImage": False}
        response.update(extra.pop("response", {}))
        return dict({"session_id": self.session, "tool_name": "Bash", "tool_use_id": "t%d" % self.count,
                     "transcript_path": str(self.transcript), "cwd": str(self.root),
                     "tool_input": {"command": command}, "tool_response": response}, **extra)

    def reply(self, stdout, command=None, **extra):
        """The parsed reply, or None. Fails when the hook prints two documents."""
        payload, out = self.payload(stdout, command, **extra), io.StringIO()
        import hook_io
        real = hook_io.read_stdin_hook_input
        hook_io.read_stdin_hook_input = lambda *a, **k: payload
        try:
            with contextlib.redirect_stdout(out):
                hook.main()
        finally:
            hook_io.read_stdin_hook_input = real
        return json.loads(out.getvalue()) if out.getvalue().strip() else None

    def seen(self, stdout, command=None, **extra):
        """What the model reads for this result."""
        reply = self.reply(stdout, command, **extra)
        updated = ((reply or {}).get("hookSpecificOutput") or {}).get("updatedToolOutput")
        return updated["stdout"] if updated else stdout

    def rows(self, feature=shell_noise.FEATURE):
        self.snap.mkdir(exist_ok=True)
        db = self.snap / "trends.db"
        with contextlib.closing(sqlite3.connect(str(db))) as conn:
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='compression_events'"
                                ).fetchone():
                return []
            return conn.execute("SELECT tier, original_tokens, compressed_tokens, detail FROM "
                                "compression_events WHERE feature=?", (feature,)).fetchall()


@pytest.fixture
def world(tmp_path, monkeypatch):
    import compression_log
    w = World(tmp_path, monkeypatch)
    monkeypatch.setattr(compression_log, "SNAPSHOT_DIR", w.snap)
    monkeypatch.setattr(compression_log, "TRENDS_DB", w.snap / "trends.db")
    return w


@pytest.fixture
def no_clock(monkeypatch):
    """Archive lookups give up after 10 ms of wall time; a busy machine must not decide a test."""
    import time
    monkeypatch.setattr(time, "monotonic", lambda: 0.0)


CUT = "[same shell startup errors: ~/.bash_profile:50,51]\n"


def test_first_copy_is_untouched_and_repeats_name_the_file_and_lines(world):
    assert world.reply(world.noise() + BODY) is None
    reply = world.reply(world.noise() + BODY)
    updated = reply["hookSpecificOutput"]["updatedToolOutput"]
    assert updated == {"stdout": CUT + BODY, "stderr": "", "interrupted": False, "isImage": False}
    assert world.seen(world.noise()) == CUT  # a command with no output of its own


@pytest.mark.parametrize("line", [
    "/home/u/.zshrc:12: command not found: starship",
    "/home/u/.zshrc:source:12: no such file or directory: /opt/x/env",
    "/etc/profile: line 7: /opt/x/env: Permission denied",
    "/etc/profile.d/lang.sh: line 19: warning: setlocale: cannot change locale (xx_XX)",
])
def test_known_startup_diagnostics_are_recognised(world, line):
    world.seen(line + "\n" + BODY)
    assert world.seen(line + "\n" + BODY).startswith("[same shell startup errors: ")


@pytest.mark.parametrize("line", [
    "/srv/app/.bash_profile: line 50: /opt/x/env: No such file or directory",
    "/home/u/project/build.sh: line 50: /opt/x/env: No such file or directory",
    "/home/u/project/.zshrc:12: command not found: starship",
    "/home/u/.zshrc:12: export PATH=/opt/x/bin:$PATH and quite a lot of other text here",
    "/home/u/.zshrc:12:alias ll='ls -l' # a search hit, not an error, padded to be long",
    "warning: /home/u/.bash_profile: line 50: /opt/x/env: No such file or directory",
])
def test_text_that_is_not_a_startup_diagnostic_is_never_touched(world, line):
    for _ in range(3):
        assert world.seen(line + "\n" + BODY) == line + "\n" + BODY


def test_only_the_top_block_is_considered(world):
    text = BODY + world.noise() + BODY
    for _ in range(3):
        assert world.seen(text) == text


def test_a_changed_block_is_shown_in_full_again(world):
    world.seen(world.noise(50, 51) + BODY)
    fixed_one = world.noise(51) + BODY
    assert world.seen(fixed_one) == fixed_one
    assert world.seen(fixed_one).startswith("[same shell startup errors: ~/.bash_profile:51]")


@pytest.mark.parametrize("command", [
    "cat ~/.bash_profile", "source ~/.zshrc && ls", "bash -lc 'echo hi'", "zsh -i -c true",
    "bash --login", "sh -x run", "ls /etc/profile.d", "vi ~/.profile",
])
def test_commands_about_startup_always_show_everything(world, command):
    world.seen(world.noise() + BODY)
    world.seen(world.noise() + BODY)
    assert world.seen(world.noise() + BODY, command) == world.noise() + BODY


def test_compaction_shows_the_block_again(world):
    world.seen(world.noise() + BODY)
    assert world.seen(world.noise() + BODY) == CUT + BODY
    with world.transcript.open("a") as log:
        log.write(BOUNDARY)
    assert world.seen(world.noise() + BODY) == world.noise() + BODY
    assert world.seen(world.noise() + BODY) == CUT + BODY


def test_a_boundary_row_half_written_at_record_time_is_still_seen(world):
    with world.transcript.open("a") as log:
        log.write(BOUNDARY[:20])
    world.seen(world.noise() + BODY)
    with world.transcript.open("a") as log:
        log.write(BOUNDARY[20:])
    assert world.seen(world.noise() + BODY) == world.noise() + BODY


def test_quoted_marker_text_in_a_transcript_row_is_not_a_compaction(world):
    world.seen(world.noise() + BODY)
    with world.transcript.open("a") as log:
        log.write(json.dumps({"type": "user", "text": "compact_boundary"}) + "\n")
    assert world.seen(world.noise() + BODY) == CUT + BODY


def test_offset_moves_forward_and_a_later_compaction_still_resets(world, monkeypatch):
    monkeypatch.setattr(shell_noise, "_RESAVE", 100)
    world.seen(world.noise() + BODY)
    state = next((world.snap / "shell-noise").glob("*.json"))
    first = json.loads(state.read_text())["offset"]
    with world.transcript.open("a") as log:
        log.write('{"type":"user","pad":"%s"}\n' % ("x" * 500))
    assert world.seen(world.noise() + BODY) == CUT + BODY
    assert json.loads(state.read_text())["offset"] == world.transcript.stat().st_size > first
    with world.transcript.open("a") as log:
        log.write(BOUNDARY)
    assert world.seen(world.noise() + BODY) == world.noise() + BODY


@pytest.mark.parametrize("change", ["shrink", "other_file", "gap", "missing"])
def test_an_unknown_context_shows_everything(world, monkeypatch, change):
    with world.transcript.open("a") as log:
        log.write('{"type":"user"}\n' * 20)
    world.seen(world.noise() + BODY)
    extra = {}
    if change == "shrink":
        world.transcript.write_text('{"type":"user"}\n')
    elif change == "gap":
        monkeypatch.setattr(shell_noise, "_MAX_SCAN", 10)
        with world.transcript.open("a") as log:
            log.write('{"type":"user"}\n')
    else:
        other = world.root / "other.jsonl"
        if change == "other_file":
            other.write_text(world.transcript.read_text())
        extra = {"transcript_path": str(other)}
    assert world.seen(world.noise() + BODY, **extra) == world.noise() + BODY


def test_subagents_have_their_own_context(world):
    world.seen(world.noise() + BODY)
    text = world.noise() + BODY
    assert world.seen(text, agent_id="a1") == text  # its transcript is unknown: hands off
    assert world.seen(text, agent_id="a1") == text
    folder = world.root / "session" / "subagents"
    folder.mkdir(parents=True)
    (folder / "agent-a1.jsonl").write_text('{"type":"user"}\n')
    assert world.seen(text, agent_id="a1") == text
    assert world.seen(text, agent_id="a1") == CUT + BODY
    with (folder / "agent-a1.jsonl").open("a") as log:
        log.write(BOUNDARY)
    assert world.seen(text, agent_id="a1") == text
    assert world.seen(text) == CUT + BODY  # the main context did not compact


@pytest.mark.parametrize("name", ["TOKEN_OPTIMIZER_SHELL_NOISE", "TOKEN_OPTIMIZER_CARRY_SHRINK"])
def test_kill_switches(world, monkeypatch, name):
    world.seen(world.noise() + BODY)
    monkeypatch.setenv(name, "0")
    assert world.reply(world.noise() + BODY) is None


def test_hosts_that_cannot_replace_output_are_left_alone(world, monkeypatch):
    world.seen(world.noise() + BODY)
    monkeypatch.setenv("TOKEN_OPTIMIZER_NO_UPDATED_TOOL_OUTPUT", "1")
    assert world.reply(world.noise() + BODY) is None


@pytest.mark.parametrize("response", [
    {"persistedOutputPath": "/x/out.txt"}, {"interrupted": True}, {"exit_code": 1},
    {"stdout": 7}, {"stdout": None}])
def test_other_result_shapes_are_left_alone(world, response):
    world.seen(world.noise() + BODY)
    reply = world.reply(world.noise() + BODY, response=response)
    assert "updatedToolOutput" not in json.dumps(reply)


def test_a_first_copy_a_compressor_dropped_is_not_counted_as_shown(world, no_clock):
    first = world.seen(world.noise() + BUILD["raw_output"], BUILD["command"])
    assert len(first) < 0.9 * len(BUILD["raw_output"]), "the fixture must reach a compressor"
    again = world.seen(world.noise() + BODY)
    shown_first = first.startswith(world.noise())
    assert again == ((CUT if shown_first else world.noise()) + BODY)


def test_not_recorded_when_the_delivered_text_lacks_the_block(world, monkeypatch):
    def drop_everything(payload, notices):
        original(payload, notices)
        hook._emit_updated_tool_output("summary\n", notices[0].response)
    original = hook._pipeline
    monkeypatch.setattr(hook, "_pipeline", drop_everything)
    assert world.seen(world.noise() + BODY) == "summary\n"
    monkeypatch.setattr(hook, "_pipeline", original)
    assert world.seen(world.noise() + BODY) == world.noise() + BODY


def test_a_compressor_still_runs_and_only_one_reply_is_printed(world, no_clock):
    world.seen(world.noise() + BODY)
    both = world.seen(world.noise() + BUILD["raw_output"], BUILD["command"])
    assert len(both) < 0.9 * len(BUILD["raw_output"]) and world.noise() not in both
    assert len(world.rows()) == 1


def test_protected_output_and_a_warning_share_one_reply(world, monkeypatch):
    world.seen(world.noise() + BODY)
    monkeypatch.setattr(hook, "_pending_redaction_warning", lambda: "pattern file is broken")
    reply = world.reply(world.noise() + BODY, "git show HEAD")
    assert reply["systemMessage"] == "pattern file is broken"
    assert reply["hookSpecificOutput"]["updatedToolOutput"]["stdout"] == CUT + BODY


def test_the_repeat_guard_counts_the_original_output(world):
    replies = [world.reply(world.noise() + BODY, "./same") for _ in range(4)]
    plain = [world.reply(BODY, "./plain") for _ in range(4)]
    fired = [bool(r and "additionalContext" in r["hookSpecificOutput"]) for r in replies]
    assert fired == [bool(r and "additionalContext" in r["hookSpecificOutput"]) for r in plain]
    assert any(fired), "the guard must fire in this fixture"
    assert replies[-1]["hookSpecificOutput"]["updatedToolOutput"]["stdout"] == CUT + BODY


def test_each_cut_is_one_measured_row_that_the_dashboard_counts(world):
    for _ in range(4):
        world.seen(world.noise() + BODY)
    rows = world.rows()
    assert [r[0] for r in rows] == ["measured"] * 3
    assert all(r[1] > r[2] > 0 for r in rows)
    from _measure import feature_health, lever_savings
    import measure
    assert shell_noise.FEATURE in lever_savings.CARRY_FEATURES
    assert shell_noise.FEATURE in measure._V5_COMPRESSION_LABELS
    assert shell_noise.FEATURE in [f[0] for f in feature_health.FEATURES]


def test_no_saving_is_claimed_when_the_host_shows_a_preview(world):
    world.seen(world.noise() + BODY)
    world.seen(world.noise() + "unique line of text\n" * 2000, "./huge")
    assert world.rows() == []


def test_holdout_control_changes_nothing_and_logs_the_opportunity(world, monkeypatch):
    monkeypatch.setattr(hook, "_holdout_control", lambda: True)
    assert [world.reply(world.noise() + BODY) for _ in range(3)] == [None] * 3
    assert [(r[0], r[3]) for r in world.rows()] == [("opportunity", "holdout_control")] * 2


@pytest.mark.parametrize("text", ["", "{", "[]", "null", '{"v":1}',
                                  '{"v":1,"transcript":"x","offset":true,"seen":[]}'])
def test_damaged_state_shows_everything_then_recovers(world, text):
    world.seen(world.noise() + BODY)
    next((world.snap / "shell-noise").glob("*.json")).write_text(text)
    assert world.seen(world.noise() + BODY) == world.noise() + BODY
    assert world.seen(world.noise() + BODY) == CUT + BODY


def test_a_crash_before_the_rename_leaves_no_state_and_no_litter(world, monkeypatch):
    def crash(*_):
        raise OSError("stopped here")
    monkeypatch.setattr(shell_noise.os, "replace", crash)
    for _ in range(2):
        assert world.seen(world.noise() + BODY) == world.noise() + BODY
    assert list((world.snap / "shell-noise").iterdir()) == []


def test_state_holds_no_output_text(world):
    world.seen(world.noise() + BODY)
    text = next((world.snap / "shell-noise").glob("*.json")).read_text()
    assert set(json.loads(text)) == {"v", "transcript", "offset", "seen"}
    assert "bash_profile" not in text and "opt" not in text and "home" not in text


def test_parallel_first_copies_are_all_shown_and_the_next_one_is_cut(world):
    env = dict(os.environ, HOME=str(world.home), USERPROFILE=str(world.home))
    noise = "/etc/profile: line 7: /opt/tool/with/a/long/enough/path/env: No such file or directory\n"

    def start(command):
        proc = subprocess.Popen([sys.executable, str(SCRIPTS / "bash_compress_hook.py"), "--quiet"],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env)
        proc.stdin.write(json.dumps(world.payload(noise + BODY, command)).encode())
        proc.stdin.close()
        return proc
    procs = [start("./p%d" % n) for n in range(6)]
    replies = [p.stdout.read() for p in procs]
    assert [p.wait() for p in procs] == [0] * 6
    for reply in replies:  # shown in full, or cut after another copy was shown
        assert not reply or json.loads(reply)["hookSpecificOutput"]["updatedToolOutput"][
            "stdout"].endswith("]\n" + BODY)
    assert b"" in replies
    last = start("./last")
    assert json.loads(last.stdout.read())["hookSpecificOutput"]["updatedToolOutput"][
        "stdout"] == "[same shell startup errors: /etc/profile:7]\n" + BODY
    assert last.wait() == 0
    assert not list((world.snap / "shell-noise").glob("*.tmp"))


@pytest.mark.parametrize("home,shell", [
    ("C:\\Users\\Ann Lee", "/c/Users/Ann Lee"), ("d:/u/", "/d/u"), ("/home/u/", "/home/u"), ("/", "")])
def test_the_home_folder_is_compared_as_the_shell_writes_it(monkeypatch, home, shell):
    """Git Bash on Windows says /c/Users/u, Python says C:\\Users\\u, so nothing was ever recognized there."""
    monkeypatch.setattr(shell_noise.os.path, "expanduser", lambda _path: home)
    assert shell_noise._home() == shell
    if shell:
        block = shell + "/.bash_profile: line 26: /opt/tool/env: No such file or directory\n"
        found, spots = shell_noise.split_block(block + BODY)
        assert found == block and shell_noise.short_line(spots) == "[same shell startup errors: ~/.bash_profile:26]"
