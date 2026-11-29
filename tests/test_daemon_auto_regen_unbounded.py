"""The daemon's automatic rebuild must not be capped like a hook.

The auto-regen child gets stdin=DEVNULL and no tty, which the dashboard
command reads as a hook run and caps at 20s. A large history needs longer, so
every automatic rebuild died ("hook budget exceeded; skipping") and the
dashboard stayed hours old. The child must declare an interactive context,
exactly like the manual Regenerate path does.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "skills" / "token-optimizer" / "scripts"))

import measure  # noqa: E402


def _auto_regen_block(source):
    start = source.index('[sys.executable, target, "dashboard", "--quiet"]')
    head = source.rfind("_regen_kwargs = dict(", 0, start)
    assert head != -1, "auto-regen spawn kwargs not found"
    return source[head:start]


def test_auto_regen_child_is_marked_interactive():
    block = _auto_regen_block(measure._generate_daemon_script())
    assert re.search(r'"TOKEN_OPTIMIZER_INTERACTIVE":\s*"1"', block), block


def test_marked_child_is_not_treated_as_hook(monkeypatch):
    monkeypatch.setenv("TOKEN_OPTIMIZER_INTERACTIVE", "1")
    monkeypatch.delenv("TOKEN_OPTIMIZER_HOOK", raising=False)
    monkeypatch.setattr(sys, "argv", ["measure.py", "dashboard", "--quiet"])
    assert measure._running_under_hook() is False
