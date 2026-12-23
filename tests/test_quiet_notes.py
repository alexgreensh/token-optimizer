"""Notes with no measured benefit are not sent on their own."""
import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_prompt_continuity_harness_dedup import CUR_SID, PRIOR_SID, SCRIPTS, _checkpoint_dir, _env, _hook
from test_prompt_continuity_topic_dedup import FULL_PROMPT, TEASER_PROMPT, _checkpoint
from test_read_cache_first_read_retarget import SESSION, _compression_events, _run_read_cache

MAPS = "TOKEN_OPTIMIZER_FIRST_READ_ACTIVE"
HINTS = "TOKEN_OPTIMIZER_PRIOR_SESSION_HINTS"


@pytest.fixture
def read(tmp_path, monkeypatch):
    def run(path, maps=None):
        monkeypatch.delenv(MAPS, raising=False)
        env = {MAPS: maps} if maps is not None else {MAPS: "unset"}  # an unknown word falls through to the default
        out = _run_read_cache(tmp_path / "snap", {"tool_name": "Read", "tool_input": {"file_path": str(path)},
                                                  "session_id": SESSION, "tool_use_id": "call-1"}, env)
        assert out.returncode == 0, out.stderr
        return json.loads(out.stdout)["hookSpecificOutput"] if out.stdout.strip() else {}
    return run


def _project(tmp_path):
    helper = tmp_path / "helper_mod.py"
    helper.write_text("def helper_one(value):\n    '''Used by the big file.'''\n    return value + 1\n" * 40)
    main = tmp_path / "main_mod.py"  # ordinary code: a file that calls itself generated is skipped
    main.write_text("import helper_mod\nfrom helper_mod import helper_one\n" + "".join(
        f"def task_{i}(value):\n    result = helper_one(value) + {i}\n    note = 'ordinary text of step {i} for the reader'\n    return result, note\n\n" for i in range(200)))
    return main


def test_first_read_brings_no_maps_by_default_and_is_still_measured(tmp_path, read):
    assert read(_project(tmp_path)) == {}
    events = _compression_events(tmp_path / "snap", SESSION)
    assert [e["tier"] for e in events if e["feature"] == "first_read_skeleton"] == ["opportunity"]


def test_maps_still_come_when_asked_for(tmp_path, read):
    out = read(_project(tmp_path), maps="1")
    assert "helper_mod.py" in out["additionalContext"] and "permissionDecision" not in out


@pytest.mark.parametrize("name", ["shot.png", "photo.jpg", "report.pdf"])
def test_reading_a_picture_or_pdf_brings_no_note(tmp_path, read, name):
    (tmp_path / name).write_bytes(b"\x00" * (2 << 20))
    assert read(tmp_path / name) == {}


@pytest.fixture
def ask(tmp_path):
    """Both hook routes, with an earlier session whose topic matches the prompt."""
    env = _env(tmp_path)
    proj = tmp_path / "proj"
    proj.mkdir()
    _checkpoint(_checkpoint_dir(env), PRIOR_SID, proj, age_s=60)

    def run(route, prompt, hints=None):
        env.pop(HINTS, None)
        if hints is not None:
            env[HINTS] = hints
        if route == "measure":
            return _hook(env, prompt, CUR_SID, proj)
        code = ("import sys, json; sys.path.insert(0, %r); import hook_context, hook_continuity as h; "
                "a = json.load(sys.stdin); print(h.continuity_prompt_hint(hook_context.build_context(), **a))" % str(SCRIPTS))
        out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=60,
                             input=json.dumps({"prompt_text": prompt, "session_id": CUR_SID, "cwd": str(proj)}))
        assert out.returncode == 0, out.stderr
        return out.stdout.strip()
    return run


@pytest.mark.parametrize("route", ["measure", "fast"])
@pytest.mark.parametrize("prompt", [FULL_PROMPT, TEASER_PROMPT])
def test_a_matching_prompt_brings_no_unasked_hint(ask, route, prompt):
    assert ask(route, prompt) == ""
    assert "Prior session" in ask(route, prompt, hints="1")  # same setup, switched on: the test can fail


@pytest.mark.parametrize("route", ["measure", "fast"])
def test_asking_for_the_last_session_still_brings_it(ask, route):
    assert "billing" in ask(route, "continue last session")
