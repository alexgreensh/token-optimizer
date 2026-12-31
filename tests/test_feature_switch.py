"""A click on a feature switch is saved, or the page says why not (5.13.93).

Runs the real command line and the real generated server on an invented home.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import test_daemon_network_rules as network
from test_daemon_network_rules import TOKEN, start  # noqa: F401  (fixture)

SCRIPTS = network.SCRIPTS
FEATURE, LOCKED, VAR = "first_read_active", "loop_detection", "TOKEN_OPTIMIZER_LOOP_DETECTION"


class Home:
    def __init__(self, root):
        self.root = root
        self.settings = root / ".claude/settings.json"
        self.settings.parent.mkdir(parents=True)
        drop = ("TOKEN_OPTIMIZER_", "CLAUDE")
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(drop)}
        self.env.update(HOME=str(root), USERPROFILE=str(root), PYTHONDONTWRITEBYTECODE="1",
                        TOKEN_OPTIMIZER_RUNTIME="claude")

    def v5(self, *args, env=None):
        ran = subprocess.run([sys.executable, str(SCRIPTS / "measure.py"), "v5", *args], capture_output=True,
                             text=True, timeout=60, env={**self.env, **(env or {})}, cwd=self.root)
        return ran.returncode, ran.stdout

    def reply(self, *args, **kw):
        code, out = self.v5(*args, "--json", **kw)
        reply = json.loads(out)
        assert reply["ok"] is (code == 0)
        return reply

    def on(self, name):
        return self.reply("states")["v5_features"][name]["enabled"]

    def config(self):
        return next(p for p in self.root.rglob("config.json") if "token-optimizer" in str(p))

    def lock(self, value="1", extra=None):
        self.settings.write_text(json.dumps({"env": {VAR: value, "KEEP": "yes"}, "model": "opus", **(extra or {})}))


@pytest.fixture
def home(tmp_path):
    return Home(tmp_path / "home")


def test_a_choice_is_saved_and_read_back(home):
    before = home.on(FEATURE)
    reply = home.reply("disable" if before else "enable", FEATURE)
    assert reply["ok"] and reply["msg"] and home.on(FEATURE) is not before
    assert reply["v5_features"][FEATURE]["enabled"] is not before


@pytest.mark.skipif(os.name == "nt", reason="a read-only folder does not stop writes on Windows")
def test_a_choice_that_was_not_saved_is_not_called_saved(home):
    assert home.reply("enable", FEATURE)["ok"]
    folder = home.config().parent
    if os.geteuid() == 0:
        pytest.skip("root writes to a read-only folder")
    folder.chmod(0o500)
    try:
        reply = home.reply("disable", FEATURE)
        code, text = home.v5("disable", FEATURE)
    finally:
        folder.chmod(0o700)
    assert reply["ok"] is False and "Nothing changed" in reply["msg"]
    assert code == 1 and "Nothing changed" in text
    assert home.on(FEATURE) is True


def test_an_unknown_feature_gets_a_reason(home):
    reply = home.reply("enable", "invented")
    assert reply["ok"] is False and "invented" in reply["msg"]


def test_a_locked_switch_says_who_decides_it(home):
    home.lock()
    state = home.reply("states")["v5_features"][LOCKED]
    assert state["source"] == "env" and state["locked_by"]["can_unlock"] is True and state["locked_by"]["var"] == VAR
    before = home.settings.read_text()
    reply = home.reply("disable", LOCKED)
    assert reply["ok"] is False and VAR in reply["msg"]
    assert home.settings.read_text() == before and home.on(LOCKED) is True


@pytest.mark.parametrize("value,on", [("1", True), ("0", False)])
def test_unlocking_removes_one_line_and_keeps_the_feature_as_it_is(home, value, on):
    home.lock(value)
    assert home.reply("enable" if on else "disable", LOCKED, "--unlock")["ok"]
    assert json.loads(home.settings.read_text()) == {"env": {"KEEP": "yes"}, "model": "opus"}
    assert home.on(LOCKED) is on
    assert home.reply("disable" if on else "enable", LOCKED)["ok"] and home.on(LOCKED) is not on


def test_a_lock_from_elsewhere_is_not_offered_an_unlock(home):
    shell = {VAR: "0"}
    for settings in (None, "1"):
        if settings:
            home.lock(settings)
        state = home.reply("states", env=shell)["v5_features"][LOCKED]
        assert state["locked_by"]["can_unlock"] is False
        before = home.settings.read_text() if settings else None
        assert home.reply("enable", LOCKED, "--unlock", env=shell)["ok"] is False
        assert (home.settings.read_text() if settings else None) == before


def test_codex_is_not_offered_an_unlock_of_the_claude_file(home):
    home.lock()
    before = home.settings.read_text()
    state = home.reply("states", env={"TOKEN_OPTIMIZER_RUNTIME": "codex"})["v5_features"][LOCKED]
    assert state["locked_by"]["can_unlock"] is False and state["locked_by"]["in_file"] is True
    assert home.settings.read_text() == before


def _real_server(start, home, monkeypatch):
    for name in list(os.environ):
        if name.startswith(("TOKEN_OPTIMIZER_", "CLAUDE")):
            monkeypatch.delenv(name)
    # The harness installs a stand-in measure.py: make it run the real one on the invented home.
    monkeypatch.setattr(network, "FAKE_MEASURE", (
        "import subprocess, sys\n"
        f"env = {home.env!r}\n"
        f"sys.exit(subprocess.run([sys.executable, {str(SCRIPTS / 'measure.py')!r}] + sys.argv[1:], env=env).returncode)\n"))
    server = start("127.0.0.1")

    def post(path, body):
        status, _, text = server.send("POST", path, body=body, X_TO_Token=TOKEN, Origin=server.local)
        return status, json.loads(text)
    return post


def test_the_background_server_saves_unlocks_and_shows_what_is_saved(start, home, monkeypatch):  # noqa: F811
    home.lock()
    post = _real_server(start, home, monkeypatch)
    before = home.on(FEATURE)
    status, reply = post("/api/v5/toggle", {"name": FEATURE, "enabled": not before})
    assert status == 200 and reply["ok"] and home.on(FEATURE) is not before
    status, reply = post("/api/v5/states", {})
    assert status == 200 and reply["v5_features"][FEATURE]["enabled"] is not before
    assert set(reply["manage"]) == {"skills", "mcp_servers"}
    log = home.root / ".claude/projects/p/s.jsonl"
    log.parent.mkdir(parents=True)
    log.write_text(json.dumps({"type": "assistant", "timestamp": "2026-12-31T10:00:00Z", "message": {
        "id": "m", "model": "claude-opus-5-6", "role": "assistant", "content": [],
        "usage": {"input_tokens": 5, "output_tokens": 7}}}) + "\n", encoding="utf-8")
    status, reply = post("/api/session-turns", {"jsonl_path": str(log)})
    assert status == 200 and [turn["output_tokens"] for turn in reply["turns"]] == [7]
    for path, code in ((home.settings, 403), (log.with_name("gone.jsonl"), 404), ("--help", 400), (7, 400)):
        status, reply = post("/api/session-turns", {"jsonl_path": path if isinstance(path, int) else str(path)})
        assert status == code and reply["msg"], path
    status, reply = post("/api/v5/toggle", {"name": LOCKED, "enabled": False})
    assert status == 409 and VAR in reply["msg"]
    status, reply = post("/api/v5/toggle", {"name": LOCKED, "enabled": True, "unlock": True})
    assert status == 200 and "locked_by" not in reply["v5_features"][LOCKED]
    status, reply = post("/api/v5/toggle", {"name": "invented", "enabled": True})
    assert status == 409 and reply["msg"]
    for bad in ("--unlock", "", None, 3):
        status, reply = post("/api/v5/toggle", {"name": bad, "enabled": True})
        assert status == 400 and reply["msg"], bad
