"""`consent --reset` holds until `consent --grant`; a fresh install's welcome still grants.

A reset clears the welcome flag, so the next SessionStart shows the data notice again.
Showing it is not consent. Invented config only, no child process, nothing scheduled.
"""
import io
import json
import sys
from contextlib import redirect_stderr, redirect_stdout

import pytest

from test_consent_gate_race_window import REPO, _load_run_py
from test_keepwarm_default_on import fresh, told, paths  # noqa: F401
from test_keepwarm_arm_dedup import m  # noqa: F401

KEY, SEEN = "enterprise_consent_shown", "v5_welcome_shown"


@pytest.fixture
def facade(fresh):  # noqa: F811
    fresh.f.CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    return fresh.f


def _put(f, **flags):
    f.CONFIG_PATH.write_text(json.dumps(flags), encoding="utf-8")
    sys.modules["_measure.config_cache"].clear()


def _config(f):
    return json.loads(f.CONFIG_PATH.read_text(encoding="utf-8"))


def _session_start(f):
    """The two steps of ensure-health (lifecycle.py): the welcome, then its flag."""
    if not f._read_config_flag(SEEN, False):
        out = io.StringIO()
        with redirect_stdout(out):
            f._show_v5_welcome()
        f._write_config_flag(SEEN, True)
        return out.getvalue()
    return ""


def _consent(f, monkeypatch, arg):
    out, err = io.StringIO(), io.StringIO()
    monkeypatch.setattr(f, "args", ["consent", arg], raising=False)
    monkeypatch.setattr(sys, "argv", ["measure.py", "consent", arg])
    # On a non-UTF-8 Windows console main() re-runs itself in UTF-8 mode and os._exit()s,
    # which would end pytest itself (as in test_run_memo).
    monkeypatch.setattr(f, "reexec_in_utf8_mode", lambda: None)
    monkeypatch.setattr(f, "enforce_utf8_io", lambda: None)
    code = 0
    with redirect_stdout(out), redirect_stderr(err):
        try:
            sys.modules["_measure.cli"].main()
        except SystemExit as stop:
            code = stop.code or 0
            if isinstance(code, str):  # the interpreter prints it to stderr and exits 1
                err.write(code)
                code = 1
    sys.modules["_measure.config_cache"].clear()
    return code, out.getvalue(), err.getvalue()


def _gate(f, monkeypatch):
    claude = f.CONFIG_PATH.parent.parent
    target = claude / "token-optimizer" / "config.json"
    if target != f.CONFIG_PATH:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(f.CONFIG_PATH.read_bytes())
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude))
    for name in ("CLAUDE_PLUGIN_DATA", "CODEX_HOME"):
        monkeypatch.delenv(name, raising=False)
    return _load_run_py()._check_consent(REPO)


def test_a_reset_survives_the_next_session_start(facade, monkeypatch):
    _put(facade, **{KEY: True, SEEN: True})
    code, out, _ = _consent(facade, monkeypatch, "--reset")
    assert code == 0 and "consent --grant" in out
    assert "DATA NOTICE" in _session_start(facade)   # what --reset promises
    assert _config(facade)[KEY] is False
    assert _session_start(facade) == ""              # the notice is shown once
    assert _config(facade)[KEY] is False and _gate(facade, monkeypatch) is False


def test_a_fresh_install_is_welcomed_and_granted_as_before(facade, monkeypatch):
    _put(facade, last_hook_heal_check=1)
    assert "DATA NOTICE" in _session_start(facade)
    assert _config(facade)[KEY] is True and _gate(facade, monkeypatch) is True


def test_granting_again_ends_the_reset(facade, monkeypatch):
    _put(facade, **{KEY: False, SEEN: False})
    _session_start(facade)
    assert _consent(facade, monkeypatch, "--grant")[0] == 0
    assert _config(facade)[KEY] is True and _gate(facade, monkeypatch) is True


def test_looking_at_the_welcome_by_hand_does_not_consent(facade):
    _put(facade, **{KEY: False, SEEN: True})
    with redirect_stdout(io.StringIO()):
        facade._show_v5_welcome()
    assert _config(facade)[KEY] is False


@pytest.mark.parametrize("arg, flag", [("--reset", True), ("--grant", False)])
def test_a_write_that_did_not_land_is_not_reported_as_done(facade, monkeypatch, arg, flag):
    _put(facade, **{KEY: flag, SEEN: True})
    monkeypatch.setattr(facade, "_write_config_flag", lambda *a: None)
    code, out, err = _consent(facade, monkeypatch, arg)
    assert code == 1 and "again" in err and "Consent reset" not in out and "Consent granted" not in out


def test_show_does_not_promise_a_backfill_after_a_reset(facade, monkeypatch):
    _put(facade, **{KEY: False, SEEN: True})
    assert "backfilled" not in _consent(facade, monkeypatch, "--show")[1]
    _put(facade, **{SEEN: True})
    assert "backfilled" in _consent(facade, monkeypatch, "--show")[1]


def test_default_on_keepwarm_stays_off_after_a_reset(facade):
    told(facade)
    assert paths(facade) == (True, True)             # on by default, notice seen
    facade._write_config_flag(KEY, False)
    sys.modules["_measure.config_cache"].clear()
    assert paths(facade) == (False, False)
    facade._write_config_flag(KEY, True)
    sys.modules["_measure.config_cache"].clear()
    assert paths(facade) == (True, True)
