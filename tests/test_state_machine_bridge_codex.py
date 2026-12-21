"""State-machine tests for Codex Bridge State (bridge-codex)."""
from __future__ import annotations

import io
import json
import os
import sys
import threading
from contextlib import redirect_stdout
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "skills" / "token-optimizer" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import codex_hook_bridge  # noqa: E402
import codex_io  # noqa: E402
import measure  # noqa: E402


def test_reachability_subagent_sprawl_states_and_torn_line_resilience(tmp_path, monkeypatch):
    """Drive ZERO_OPEN -> BELOW_THRESHOLD -> SPRAWL_ALERTING -> ZERO_OPEN, plus torn lines and negative clamp."""
    qdir = tmp_path / "qcache"
    qdir.mkdir(parents=True)
    monkeypatch.setattr(measure, "QUALITY_CACHE_DIR", qdir)
    monkeypatch.setattr(codex_hook_bridge, "_subagent_only", False)
    sid = "sess_codex_001"

    # 1. ZERO_OPEN
    assert codex_hook_bridge._open_subagent_count(sid) == 0

    # Extra stops never make open_count negative (I-BX1)
    codex_hook_bridge._record_subagent_event(sid, "stop")
    assert codex_hook_bridge._open_subagent_count(sid) == 0

    # 2. BELOW_THRESHOLD (1..7): handle_subagent_start stays silent
    for i in range(codex_hook_bridge._SUBAGENT_SPRAWL_THRESHOLD - 1):
        monkeypatch.setattr(codex_hook_bridge, "read_stdin_hook_input", lambda: {"session_id": sid})
        buf = io.StringIO()
        with redirect_stdout(buf):
            codex_hook_bridge.handle_subagent_start()
        assert buf.getvalue().strip() == ""
    assert codex_hook_bridge._open_subagent_count(sid) == codex_hook_bridge._SUBAGENT_SPRAWL_THRESHOLD - 2

    # Bring open count up to threshold (accounting for the 1 extra stop above)
    codex_hook_bridge._record_subagent_event(sid, "start")
    buf = io.StringIO()
    with redirect_stdout(buf):
        codex_hook_bridge.handle_subagent_start()
    out = json.loads(buf.getvalue())
    assert out["hookSpecificOutput"]["hookEventName"] == "SubagentStart"
    assert "sprawl" in out["hookSpecificOutput"]["additionalContext"]

    # 3. Torn/corrupt JSON line in log is skipped safely (I-BX2)
    log_path = codex_hook_bridge._subagent_log_path(sid)
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write('{"event": "partial-crash\n')
    assert codex_hook_bridge._open_subagent_count(sid) == codex_hook_bridge._SUBAGENT_SPRAWL_THRESHOLD


def test_concurrency_subagent_events_no_lost_updates(tmp_path, monkeypatch):
    """Concurrent O_APPEND subagent events lose zero records."""
    qdir = tmp_path / "qcache"
    qdir.mkdir(parents=True)
    monkeypatch.setattr(measure, "QUALITY_CACHE_DIR", qdir)
    monkeypatch.setattr(codex_hook_bridge, "_subagent_only", False)
    sid = "sess_codex_race"
    barrier = threading.Barrier(4)

    def spawner():
        barrier.wait(timeout=5)
        for _ in range(5):
            codex_hook_bridge._record_subagent_event(sid, "start")

    threads = [threading.Thread(target=spawner) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert codex_hook_bridge._open_subagent_count(sid) == 20


def test_codex_config_toml_managed_edit_and_guards(tmp_path):
    """Drive UNCONFIGURED -> INSTALLED -> REFUSED (symlink, unrelated key drift, CRLF preservation)."""
    home = tmp_path / ".codex"
    home.mkdir()
    cfg = home / "config.toml"
    cfg.write_bytes(b'model = "gpt-5"\r\n[tui]\r\ntheme = "dark"\r\n')

    # Valid managed edit preserves CRLF and unrelated keys (I-BX4, I-BX6)
    action = codex_io.edit_install_config(
        home,
        lambda txt: ('experimental_compact_prompt_file = "/tmp/p.md"\n' + txt, "installed"),
        {"experimental_compact_prompt_file": "/tmp/p.md"},
    )
    assert action == "installed"
    raw = cfg.read_bytes()
    assert b"\r\n" in raw
    assert b'theme = "dark"' in raw

    # Unrelated key mutation is REFUSED (I-BX4)
    with pytest.raises(ValueError, match="unrelated"):
        codex_io.edit_install_config(
            home,
            lambda txt: (txt.replace('model = "gpt-5"', 'model = "hacked"'), "bad"),
            {"experimental_compact_prompt_file": "/tmp/p.md"},
        )

    # Symlinked config.toml is REFUSED (I-BX5)
    other = tmp_path / "other.toml"
    other.write_text('model = "x"\n', encoding="utf-8")
    cfg.unlink()
    cfg.symlink_to(other)
    with pytest.raises(ValueError, match="symlink"):
        codex_io.read_install_config(cfg)
