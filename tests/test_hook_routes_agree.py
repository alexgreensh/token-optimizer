"""The default hook route must do what the other one does: say the same, save the same.

The launcher's short route had its own smaller refresh and its own smaller
save. A session on it got no loop warning, no save between turns, and
checkpoints without the decisions made. Nothing noticed, because the hook
tests only ran the long route (see tests/_hook_harness.py).
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _hook_harness import (  # noqa: E402
    REPO, SESSION_ID, consented_home, hook_command, monitored_copy, payload, run_hook)

pytestmark = pytest.mark.skipif(os.name == "nt", reason="drives the hooks.json command through /bin/sh")

OTHER_SESSION = "7b1d2c3e-0000-4e8f-9a1b-135135135135"
LOOPING = "please fix the failing parser test again, it still fails with the same error"


def _transcript(home: Path, project: Path, tokens: int) -> Path:
    rows = []
    for i in range(24):
        looping = i >= 18
        base = {"sessionId": SESSION_ID, "cwd": str(project), "timestamp": "2026-12-01T09:%02d:00.000Z" % i}
        rows.append({**base, "type": "user", "uuid": f"u{i}", "message": {
            "role": "user", "content": LOOPING if looping else f"task {i}: build part {i} of the parser in f{i % 7}.py"}})
        rows.append({**base, "type": "assistant", "uuid": f"a{i}", "message": {
            "role": "assistant", "id": f"m{i}", "model": "claude-opus-4-6",
            "usage": {"input_tokens": 5, "output_tokens": 50, "cache_creation_input_tokens": 300,
                      "cache_read_input_tokens": tokens * (i + 1) // 24},
            "content": [
                {"type": "text", "text": "I will fix it." if looping else f"I decided to use plan {i} because it is shorter."},
                {"type": "tool_use", "id": f"t{i}", "name": "Edit",
                 "input": {"file_path": str(project / f"f{i % 7}.py"), "old_string": "a", "new_string": "b"}}]}})
        rows.append({**base, "type": "user", "uuid": f"r{i}", "message": {
            "role": "user", "content": [{"type": "tool_result", "tool_use_id": f"t{i}", "content": "ok"}]}})
    # A subagent's own prompt belongs to the subagent, not to the user's session.
    rows.append({"type": "user", "uuid": "side", "isSidechain": True, "sessionId": SESSION_ID, "cwd": str(project),
                 "timestamp": "2026-12-01T09:40:00.000Z",
                 "message": {"role": "user", "content": "SUBAGENT ONLY: survey the lexer"}})
    path = home / ".claude" / "projects" / re.sub(r"[/.]", "-", str(project)) / f"{SESSION_ID}.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    return path


class _Session:
    def __init__(self, base: Path, route: str, tokens: int):
        # Folder names of one length: the product cuts long paths, so both routes must cut at the same place.
        self.base, self.route, self.tokens = base / route.ljust(5, "x"), route, tokens
        self.base.mkdir()
        self.home, self.project = consented_home(self.base), self.base / "proj"
        self.project.mkdir()
        self.transcript = _transcript(self.home, self.project, tokens)
        self.state = self.home / ".claude" / "token-optimizer"

    def fire(self, event: str, needle: str = "", matcher: str | None = None, **more):
        """One hook, with the refresh throttle, its lock's reservation and the save cooldown run out."""
        for lease in self.state.glob("quality-cache-*.qlease"):
            lease.unlink()  # nobody holds it: _settle() saw every job end
        for path in self.state.glob("quality-cache-*.json"):
            cache = json.loads(path.read_text(encoding="utf-8"))
            if "last_checkpoint_epoch" in cache:
                cache["last_checkpoint_epoch"] = 1
                path.write_text(json.dumps(cache), encoding="utf-8")
            os.utime(path, (time.time() - 1000,) * 2)
        before = set(self._saves())
        proc = run_hook(hook_command(event, needle), REPO,
                        {**payload(event, matcher, self.transcript, self.project), **more}, self.home,
                        self.base / "raises.jsonl", route=self.route,
                        extra_env={"TOKEN_OPTIMIZER_COLD_COMPILE_WAIT_S": "300"})
        assert proc.returncode == 0, proc.stderr[-2000:]
        self._settle()
        new = [self._plain(p.read_text(encoding="utf-8")) for p in self._saves() if p not in before]
        return self._plain(proc.stdout), sorted(new)

    def _settle(self, seconds=120):
        """Wait for the background jobs the hook started: some of them save too."""
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            running = subprocess.run(["ps", "-axww", "-o", "command="], capture_output=True, text=True).stdout
            if str(self.base) not in running:
                return
            time.sleep(0.1)
        raise AssertionError("background jobs did not finish")

    def _saves(self):
        return sorted((self.state / "checkpoints").glob("*.md"))

    def _plain(self, text: str) -> str:
        text = text.replace(str(self.base), "<base>").replace(str(self.base).strip("/").replace("/", "-"), "<base>")
        text = re.sub(r"\d{4}-\d\d-\d\d[T ]\d\d:?\d\d:?\d\d[^\s\"<]*|\d{8}-\d{6}[-\d]*", "<time>", text)
        text = re.sub(r"<time>u[0-9a-f]{16}", "<time>", text)  # the random part of a save's name
        return re.sub(r"\b\d+ ?(s|sec|seconds?|m|min|minutes?) ago\b|\bjust now\b", "<ago>", text)

    def cache(self) -> dict:
        (path,) = self.state.glob("quality-cache-*.json")
        return json.loads(path.read_text(encoding="utf-8"))


@pytest.fixture(params=[60_000, 170_000], ids=["roomy", "nearly-full"])
def both(request, tmp_path):
    return [_Session(tmp_path, route, request.param) for route in ("long", "short")]


def test_a_whole_session_says_and_saves_the_same(both):
    steps = [
        ("SessionStart", "", None, {}),
        ("UserPromptSubmit", "", None, {"prompt": LOOPING}),
        ("PreToolUse", "checkpoint-trigger", "Agent", {}),
        ("PreCompact", "compact-capture --trigger auto", None, {}),
        ("PostCompact", "quality-cache --force", None, {}),
        ("SessionStart", "", None, {"source": "compact"}),
        ("StopFailure", "", None, {}),
        ("Stop", "", None, {}),
        ("SessionStart", "", None, {"source": "resume"}),
        ("SessionStart", "", None, {"source": "clear"}),
        ("SessionStart", "", None, {"session_id": OTHER_SESSION, "transcript_path": ""}),
        ("UserPromptSubmit", "", None, {"session_id": OTHER_SESSION, "transcript_path": "",
                                        "prompt": "continue the parser work where we left off"}),
    ]
    said_loop = saved = restored = 0
    for event, needle, matcher, more in steps:
        (long_said, long_saved), (short_said, short_saved) = (s.fire(event, needle, matcher, **more) for s in both)
        assert short_said == long_said, event
        assert short_saved == long_saved, event
        said_loop += "Loop:" in short_said
        saved += len(short_saved)
        restored += "I decided to use plan" in short_said or "recovery" in short_said
        assert "SUBAGENT ONLY" not in "".join(short_saved), event
    # Controls: the session is one where there was something to say and to save.
    # Nearly full, the product holds back routine messages on purpose.
    assert bool(said_loop) == (both[0].tokens < 100_000) and saved >= 5 and restored
    long_cache, short_cache = (s.cache() for s in both)
    assert set(short_cache) == set(long_cache)
    for key in ("score", "fill_pct", "compactions", "turns", "tool_calls", "decisions_found", "total_messages",
                "milestones_captured", "progressive_bands_captured", "last_checkpoint_trigger"):
        assert short_cache.get(key) == long_cache.get(key), key


def test_a_prompt_in_a_new_session_leaves_the_other_sessions_alone(tmp_path):
    """A session without a transcript yet: the newest one is another session's."""
    session = _Session(tmp_path, "short", 170_000)
    session.fire("SessionStart")
    session.fire("PostCompact", "quality-cache --force")
    before = session.cache()
    new = {"session_id": OTHER_SESSION, "transcript_path": "", "prompt": "continue the parser work"}
    for event in ("SessionStart", "UserPromptSubmit"):
        _said, saves = session.fire(event, **new)
        assert saves == [], event
    after = session.cache()
    # The harness itself sets the save clock back.
    assert {**after, "last_checkpoint_epoch": 0} == {**before, "last_checkpoint_epoch": 0}
    # Control: its own prompt does refresh and save.
    _said, saves = session.fire("UserPromptSubmit", prompt=LOOPING)
    assert saves


@pytest.mark.parametrize("event, needle, trigger", [
    ("Stop", "", "stop"), ("StopFailure", "", "stop-failure"), ("PreCompact", "compact-capture --trigger auto", "auto")])
def test_each_save_on_the_default_route_is_a_full_one(tmp_path, event, needle, trigger):
    session = _Session(tmp_path, "short", 60_000)
    _said, saves = session.fire(event, needle)
    # Stop has two: its own, and its background job's.
    matching = [s for s in saves if f"| Trigger: {trigger} |" in s]
    assert matching and all("## Key Decisions" in s and "I decided to use plan" in s for s in matching)


def test_the_harness_takes_the_route_it_names(tmp_path, tmp_path_factory):
    """The blind spot itself: which file did the launcher start?"""
    root = monitored_copy(tmp_path_factory)
    seen = {}
    for route in ("short", "long"):
        home, project = consented_home(tmp_path / route), tmp_path / f"proj-{route}"
        project.mkdir()
        shim = tmp_path / f"{route}.txt"
        for name in ("fast_dispatch.py", "run.py"):
            entry = root / "hooks" / name
            entry.with_name(name + ".kept").write_bytes(entry.read_bytes())
            entry.write_text(f"open({str(shim)!r}, 'a').write({name!r} + ' ')\n", encoding="utf-8")
        try:
            run_hook(hook_command("Stop"), root, payload("Stop", None, tmp_path / "none.jsonl", project), home,
                     tmp_path / "raises.jsonl", route=route)
        finally:
            for name in ("fast_dispatch.py", "run.py"):
                (root / "hooks" / (name + ".kept")).replace(root / "hooks" / name)
        seen[route] = shim.read_text(encoding="utf-8").split()
    assert seen == {"short": ["fast_dispatch.py"], "long": ["run.py"]}
