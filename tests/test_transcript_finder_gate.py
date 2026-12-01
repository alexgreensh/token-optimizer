"""Only Claude Code, and Codex through its adapter, get transcripts from the finder."""
import os
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "token-optimizer" / "scripts"))
import measure  # noqa: E402

NOT_CLAUDE = ["grok", "copilot", "opencode", "devin", "hermes", "cursor", "antigravity",
              "jcode", "unknown"]


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(measure, "CLAUDE_DIR", tmp_path / "claude")
    files = []
    for name, age in (("p1/new", 1), ("p2/old", 60)):
        path = tmp_path / "claude" / "projects" / (name + ".jsonl")
        path.parent.mkdir(parents=True)
        path.write_text("{}\n")
        when = time.time() - age * 86400
        os.utime(path, (when, when))
        files.append((path, path.stat().st_mtime, path.parent.name))
    return files


def _runtime(monkeypatch, name):
    monkeypatch.setattr(measure, "detect_runtime", lambda: name)


@pytest.mark.parametrize("runtime", NOT_CLAUDE)
@pytest.mark.parametrize("days", [30, None])
def test_another_runtime_gets_no_claude_transcripts(home, monkeypatch, runtime, days):
    _runtime(monkeypatch, runtime)
    assert measure._find_all_jsonl_files(days) == []


def test_claude_still_gets_its_files_newest_first(home, monkeypatch):
    _runtime(monkeypatch, "claude")
    assert measure._find_all_jsonl_files(30) == home[:1]
    assert measure._find_all_jsonl_files(None) == home


@pytest.mark.parametrize("days,passed", [(30, 30), (None, 36500)])
def test_codex_still_goes_through_its_adapter(home, monkeypatch, days, passed):
    _runtime(monkeypatch, "codex")
    asked = []
    own = [("rollout.jsonl", 1.0, "p")]
    monkeypatch.setattr(measure.codex_session, "find_all_jsonl_files", lambda n: asked.append(n) or own)
    assert measure._find_all_jsonl_files(days) == own
    assert asked == [passed]


def test_cowork_is_claude(home, monkeypatch):
    """Cowork refines the claude runtime, it is not another one."""
    import runtime_env
    for name in ("TOKEN_OPTIMIZER_RUNTIME", "CODEX_HOME", "CLAUDE_PLUGIN_ROOT", "CLAUDE_PLUGIN_DATA"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(runtime_env, "_opencode_process_signal", lambda: False)
    monkeypatch.setenv("TOKEN_OPTIMIZER_REMOTE_HOST", "cowork")
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", "/vm/plugins/synced/token-optimizer")
    assert runtime_env.is_cowork() and runtime_env.detect_runtime() == "claude"
    _runtime(monkeypatch, runtime_env.detect_runtime())
    assert measure._find_all_jsonl_files(None) == home
