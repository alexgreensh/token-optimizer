"""The welcome grants consent only where no gate already reads an opt-out."""
import json

import pytest

from test_consent_per_runtime import KEY, SCRIPTS, Box, OFF, ON

WELCOME = """
import sys
sys.path.insert(0, sys.argv[1])
import measure
measure._show_v5_welcome()
print("shown")
"""


def welcome(box):
    assert box.ask(WELCOME, SCRIPTS) == "shown"


def own_flag(box):
    path = box.config()
    return json.loads(path.read_text(encoding="utf-8")).get(KEY) if path.exists() else None


@pytest.mark.parametrize("flags", [None, {"last_hook_heal_check": 1}])
def test_a_claude_reset_holds_through_a_fresh_codex_welcome(tmp_path, flags):
    box = Box(tmp_path, "codex")
    box.put(box.config("claude"), **{KEY: False})
    if flags is not None:
        box.put(box.config(), **flags)
    assert box.gates() == OFF
    welcome(box)
    assert own_flag(box) is not True
    assert box.gates() == OFF
    assert box.gates() == OFF


@pytest.mark.parametrize("runtime", ["claude", "codex"])
def test_with_no_opt_out_anywhere_the_welcome_still_grants(tmp_path, runtime):
    box = Box(tmp_path, runtime)
    welcome(box)
    assert own_flag(box) is True
    assert box.gates() == ON


def test_a_reset_on_the_running_runtime_still_holds_through_its_welcome(tmp_path):
    box = Box(tmp_path, "codex")
    box.put(box.config(), **{KEY: True})
    box.consent("--reset")
    welcome(box)
    assert own_flag(box) is False
    assert box.gates() == OFF
