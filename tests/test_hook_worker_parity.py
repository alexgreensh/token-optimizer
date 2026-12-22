"""Real hooks, real manifest, two identical homes: ordinary path against worker.

The same session is played into both homes. Everything a hook can affect must
match after each firing: exit code, stdout, stderr, and at the end every file
under the home and every row of every database. Only values that differ between
any two runs of the ordinary path itself (clock, process ids, random ids, the
home's own path) are normalised, and test_the_ordinary_path_matches_itself
holds the normaliser to that: it plays the session twice the ordinary way.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
pytestmark = [
    pytest.mark.skipif(sys.platform not in ("darwin", "linux"), reason="the worker is macOS and Linux only"),
    pytest.mark.skipif(not os.access("/usr/bin/perl", os.X_OK), reason="the client needs /usr/bin/perl"),
]
SESSION = "11111111-2222-4333-8444-555555555555"
HOOKS = json.loads((REPO / "hooks/hooks.json").read_text())["hooks"]


def _session(project):
    listing = "\n".join(f"./src/module_{i % 40}/file_{i}.py" for i in range(700))
    log = "\n".join(f"INFO step {i} finished in {i * 7 % 90} ms" for i in range(600)) + "\nERROR build failed at step 599"
    source = str(project / "big.py")
    read = dict(tool_name="Read", tool_input=dict(file_path=source))
    text = Path(source).read_text()
    return [
        ("SessionStart", "startup", dict(source="startup")),
        ("UserPromptSubmit", "", dict(prompt="fix the parser bug in big.py")),
        ("PreToolUse", "Read", read),
        ("PostToolUse", "Read", dict(read, tool_response=dict(type="text", file=dict(filePath=source, content=text)))),
        ("PreToolUse", "Read", read),
        ("PostToolUse", "Bash", dict(tool_name="Bash", tool_input=dict(command="find . -name '*.py'"), tool_response=dict(stdout=listing, stderr=""))),
        ("PostToolUse", "Bash", dict(tool_name="Bash", tool_input=dict(command="make all"), tool_response=dict(stdout=log, stderr=""))),
        ("PostToolUse", "mcp__db__query", dict(tool_name="mcp__db__query", tool_input=dict(q="select"), tool_response=listing)),
        ("PostToolUse", "Edit", dict(tool_name="Edit", tool_input=dict(file_path=source, old_string="a", new_string="b"), tool_response="ok")),
        ("UserPromptSubmit", "", dict(prompt="now run the tests")),
        ("PreCompact", "auto", dict(trigger="auto")),
        ("PostCompact", "auto", dict(trigger="auto")),
        ("SessionStart", "compact", dict(source="compact")),
        ("CwdChanged", "", dict(old_cwd="/", new_cwd=str(project))),
        ("Stop", "", dict(stop_hook_active=False)),
        ("SessionEnd", "other", dict(reason="other")),
    ]


class Home:
    def __init__(self, base, worker, record=True):
        self.root = _plugin(base)
        self.home, self.worker = base / "home", worker
        self.project = self.home / "project"
        self.project.mkdir(parents=True)
        (self.project / "big.py").write_text("".join(f"def f{i}(a):\n    return a + {i}\n\n" for i in range(500)))
        config = self.home / ".claude/token-optimizer"
        config.mkdir(parents=True)
        (config / "config.json").write_text('{"v5_welcome_shown": true, "enterprise_consent_shown": true}')
        self.transcript = self.home / ".claude/projects/p" / f"{SESSION}.jsonl"
        self.transcript.parent.mkdir(parents=True)
        rows = [dict(type="user" if i % 2 == 0 else "assistant", uuid=f"u{i}", sessionId=SESSION, timestamp="2026-12-01T00:00:00Z",
                     message=dict(role="user" if i % 2 == 0 else "assistant", content=[dict(type="text", text=f"message {i} " * 30)],
                                  **({"model": "claude-opus-5-5", "id": f"m{i}", "usage": dict(input_tokens=5, output_tokens=50, cache_read_input_tokens=900 * i, cache_creation_input_tokens=300)} if i % 2 else {})))
                for i in range(80)]
        self.transcript.write_text("".join(json.dumps(r) + "\n" for r in rows))
        os.utime(self.transcript, (1_796_000_000, 1_796_000_000))
        self.inode = str(self.transcript.stat().st_ino)
        self.dir = self.home / ".cache/token-optimizer/hook-worker"
        self.env = dict(PATH=os.environ["PATH"], HOME=str(self.home), TMPDIR=str(self.home / "tmp"), CLAUDE_PLUGIN_ROOT=str(self.root),
                        CLAUDE_CONFIG_DIR=str(self.home / ".claude"), CLAUDE_PROJECT_DIR=str(self.project), CLAUDECODE="1",
                        CLAUDE_CODE_SESSION_ID=SESSION, TOKEN_OPTIMIZER_HOOK_WORKER="1" if worker else "0",
                        # Which handlers finish must not depend on how busy this machine is.
                        TOKEN_OPTIMIZER_HOOK_BUDGET_MS="300000",
                        # Compile in the hook: the gate's own compiler is a background job.
                        TOKEN_OPTIMIZER_COLD_COMPILE_WAIT_S="-1")
        (self.home / "tmp").mkdir()
        if record:
            self.env["PARITY_RECORD_SPAWNS"] = str(self.home / "spawned.jsonl")

    def fire(self, event, matcher, body, number):
        payload = dict(session_id=SESSION, transcript_path=str(self.transcript), cwd=str(self.project),
                       hook_event_name=event, tool_use_id=f"toolu_{number}", **body)
        results = []
        for group in HOOKS.get(event, ()):
            wanted = group.get("matcher") or ""
            if wanted and wanted != "*" and matcher and not re.fullmatch(wanted, matcher):
                continue
            for hook in group["hooks"]:
                proc = subprocess.run(["/bin/sh", "-c", hook["command"]], cwd=self.project, env=self.env,
                                      input=json.dumps(payload).encode(), capture_output=True, timeout=300)
                results.append((proc.returncode, self.plain(proc.stdout.decode()), self.plain(proc.stderr.decode())))
        return results

    def plain(self, text):
        text = text.replace(str(self.home), "<HOME>").replace(re.sub(r"[^A-Za-z0-9]", "-", str(self.home)), "<HOME>")
        text = re.sub(rf"\b{self.inode}\b", "<INODE>", text)
        text = re.sub(r"(?<![0-9a-zA-Z])u?[0-9a-f]{12,64}\b", "<HEX>", text)
        text = re.sub(r"\b\d{4}-\d\d-\d\d[T ]\d\d:\d\d(:\d\d(\.\d+)?)?(Z|[+-]\d\d:?\d\d)?", "<TIME>", text)
        # One cleanup job per minute: a play that crosses a minute queues it twice.
        text = re.sub(r"-\d{8}(?=\.pending|\")", "-<MINUTE>", text)
        text = re.sub(r"\b\d{8}[-_T]?\d{6}(-?\d+)?\b", "<TIME>", text)
        text = re.sub(r"\b1[789]\d{8}(\.\d+)?\b|\b1[789]\d{11}\b|\b1[789]\d{17}\b", "<EPOCH>", text)
        text = re.sub(r'("(?:pid|ppid|pgid|sid|dev|ino|inode|[a-z_]*(?:_ms|_ns|duration|elapsed|seconds|latency)[a-z_]*)": ?)[-\d.]+(e-?\d+)?', r"\1<N>", text)
        return re.sub(r"(?<=[-_.])\d{3,7}(?=[-_.]|$)", "<N>", text)

    @staticmethod
    def cell(value):
        # A raw 32-byte value is a digest; the ones here cover the inode.
        return "<DIGEST>" if isinstance(value, bytes) and len(value) == 32 else str(value)

    @staticmethod
    def rows(db, table):
        if table != "activity_log":
            return db.execute(f'select * from "{table}"')
        # Queued rows are stored in folder-listing order of random file names,
        # so ids are arbitrary on any path. Readers order by timestamp.
        found = db.execute("select tool_name, tool_bucket, has_error from activity_log order by timestamp, id")
        return [(n, *row) for n, row in enumerate(found)]

    def effects(self):
        """Every file and every database row under the home, normalised."""
        found = {}
        for path in sorted(self.home.rglob("*")):
            rel = self.plain(str(path.relative_to(self.home)))
            if path.is_dir() or "/hook-worker/" in f"/{rel}" or "pycache" in rel or rel.endswith((".pyc", "-wal", "-shm")) or path.is_socket():
                continue
            raw = path.read_bytes()
            if raw[:16] == b"SQLite format 3\0":
                db = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=60)
                tables = [r[0] for r in db.execute("select name from sqlite_master where type='table' order by name")]
                found[rel] = {t: sorted(self.plain(json.dumps([self.cell(c) for c in row])) for row in self.rows(db, t)) for t in tables}
                db.close()
            elif raw or path.name not in ("spawned.jsonl",):
                found.setdefault(rel, []).append((oct(path.stat().st_mode & 0o777), self.plain(raw.decode("utf-8", "replace"))))
        return {k: sorted(v) if isinstance(v, list) else v for k, v in found.items()}

    def settle(self, seconds=120):
        """Wait for every detached job these hooks started. They name our plugin copy."""
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            lines = subprocess.run(["ps", "-axww", "-o", "command="], capture_output=True, text=True).stdout.splitlines()
            if not any(str(self.root) in line and "hook_worker.py" not in line for line in lines):
                return
            time.sleep(0.25)
        raise AssertionError("background jobs did not finish")

    def stop(self):
        for lock in self.dir.glob("*.lock") if self.dir.is_dir() else ():
            pid = int(lock.read_text().strip() or 0)
            command = subprocess.run(["ps", "-ww", "-o", "command=", "-p", str(pid)], capture_output=True, text=True).stdout if pid > 1 else ""
            if str(self.dir) in command:
                os.kill(pid, signal.SIGTERM)


# A background job races the hooks that follow it, on either path. What a hook
# decides is whether to start one and with what, so that is what is compared.
RECORD = """    if os.environ.get("PARITY_RECORD_SPAWNS"):
        import json
        env = dict(kwargs.get("env") or os.environ)
        for own in ("_", "SHLVL", "OLDPWD", "TOKEN_OPTIMIZER_HOOK_WORKER"):
            env.pop(own, None)
        with open(os.environ["PARITY_RECORD_SPAWNS"], "a") as out:
            out.write(json.dumps([list(map(str, argv)), sorted(env.items()), str(kwargs.get("cwd") or os.getcwd())]) + "\\n")
        argv = ["true"]
"""


def _plugin(base, plant=()):
    """A plugin copy whose handlers are never cut off by the clock. Which ones
    finish in time depends on the machine's load, on either path."""
    root = base / "plugin"
    if not root.exists():
        ignore = shutil.ignore_patterns("__pycache__", "*.pyc")
        for part in ("hooks", ".claude-plugin", "skills/token-optimizer"):
            shutil.copytree(REPO / part, root / part, ignore=ignore)
        for name, limit in (("posttooluse", "2.5"), ("sessionstart", "18.0"), ("userpromptsubmit", "15.0"), ("stop", "13.0")):
            path = root / f"hooks/{name}_runner.py"
            text = path.read_text()
            assert text.count(f"_RUNNER_TOTAL_BUDGET = {limit}") == 1
            path.write_text(text.replace(f"_RUNNER_TOTAL_BUDGET = {limit}", "_RUNNER_TOTAL_BUDGET = 300.0"))
        path = root / "skills/token-optimizer/scripts/spawn_utils.py"
        text, launch = path.read_text(), "    try:\n        return subprocess.Popen(argv, **kwargs)\n"
        assert text.count(launch) == 1
        path.write_text(text.replace(launch, RECORD + launch))
        for name, old, new in plant:
            text = (root / name).read_text()
            assert text.count(old) == 1, old
            (root / name).write_text(text.replace(old, new))
    return root


def _start_worker(home, base):
    """Start it from a config folder that is not part of the comparison."""
    aside = base / "aside"
    shutil.copytree(home.home / ".claude/token-optimizer", aside / "token-optimizer", dirs_exist_ok=True)
    subprocess.run(["/bin/sh", "-c", HOOKS["CwdChanged"][0]["hooks"][0]["command"]], cwd="/",
                   env={**home.env, "CLAUDE_CONFIG_DIR": str(aside)}, input=b"{}", capture_output=True)
    end = time.monotonic() + 90
    while time.monotonic() < end and not (home.dir.is_dir() and any(p.is_socket() for p in home.dir.iterdir())):
        time.sleep(0.05)
    assert any(p.is_socket() for p in home.dir.iterdir()), "no worker"


def _session_effects(base, worker, **env):
    """Play the session in base/home. Every play uses that same path, because
    ids derived from the path would otherwise differ between any two homes."""
    home = Home(base, worker)
    home.env.update(env)
    try:
        if worker:
            _start_worker(home, base)
        said = [(event, matcher, home.fire(event, matcher, body, number))
                for number, (event, matcher, body) in enumerate(_session(home.project))]
        home.settle()
        return said, home.effects()
    finally:
        home.stop()
        home.home.rename(base / f"home-{len(list(base.iterdir()))}")


def _play(tmp_path, workers, **env):
    (said_a, a), (said_b, b) = (_session_effects(tmp_path, worker, **env) for worker in workers)
    difference = [(n, x[0], x[1], (x[2], y[2])) for n, (x, y) in enumerate(zip(said_a, said_b)) if x != y]
    difference += [(name, a.get(name), b.get(name)) for name in sorted(set(a) | set(b)) if a.get(name) != b.get(name)]
    return difference, a


@pytest.mark.parametrize("worker", [False, True])
def test_session_end_hands_over_its_background_job(tmp_path, worker):
    """The job runs in a separate process on both paths. The hook's part is
    starting exactly one, for this session's end."""
    home = Home(tmp_path, worker)
    try:
        if worker:
            _start_worker(home, tmp_path)
        assert all(code == 0 and not err for code, _, err in home.fire("SessionEnd", "other", dict(reason="other"), 1))
        started = [json.loads(line)[0] for line in (home.home / "spawned.jsonl").read_text().splitlines()]
        (flush,) = [argv for argv in started if "session-end-flush-worker" in argv]
        assert flush[flush.index("--trigger") + 1] == "end" and SESSION in flush
    finally:
        home.stop()


def _show(difference):
    return "\n\n".join(str(d)[:1500] for d in difference[:12])


def test_the_ordinary_path_matches_itself(tmp_path):
    difference, effects = _play(tmp_path, (False, False))
    assert not difference, _show(difference)
    assert len(effects) > 10 and any(isinstance(v, dict) and any(v.values()) for v in effects.values())


# With PYTHONPATH set the launcher starts run.py, not the shorter fast_dispatch.py.
@pytest.mark.parametrize("env", [{}, {"PYTHONPATH": "/nowhere"}], ids=["short_route", "long_route"])
def test_the_worker_matches_the_ordinary_path(tmp_path, env):
    difference, _ = _play(tmp_path, (False, True), **env)
    assert not difference, _show(difference)


@pytest.mark.parametrize("old, new", [
    # Modules imported before the request keep the settings of another firing.
    ("            del sys.modules[name]\n", "            pass\n"),
    # The hook runs with the worker's environment instead of the host's.
    ("    os.environ.clear()\n    os.environ.update(request[\"env\"])\n", ""),
    # Output still buffered at the end is dropped.
    ("            stream.flush()\n", "            pass\n"),
])
def test_a_broken_worker_is_noticed(tmp_path, old, new):
    _plugin(tmp_path, [("hooks/hook_worker.py", old, new)])
    difference, _ = _play(tmp_path, (False, True))
    assert difference
