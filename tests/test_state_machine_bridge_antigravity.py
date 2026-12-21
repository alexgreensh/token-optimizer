"""State-machine tests for Antigravity Bridge State (bridge-antigravity)."""
from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "skills" / "token-optimizer" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import antigravity_hook_bridge as agy  # noqa: E402
import runtime_env  # noqa: E402


@pytest.fixture(autouse=True)
def _hermetic_bridge_env(tmp_path, monkeypatch):
    """Pin bridge and runtime_env in sys.modules against earlier reloads."""
    monkeypatch.syspath_prepend(str(SCRIPTS_DIR))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setitem(sys.modules, "runtime_env", runtime_env)
    monkeypatch.setitem(sys.modules, "antigravity_hook_bridge", agy)


def test_reachability_all_named_states_and_idempotency(tmp_path, monkeypatch):
    """Drive consent, nudge-state (UNSENT -> NUDGED_70 -> NUDGED_85 -> SWEPT), restore, and rollup lease."""
    home = tmp_path / ".gemini"
    to_dir = home / "token-optimizer"
    to_dir.mkdir(parents=True)
    monkeypatch.setattr(runtime_env, "antigravity_home", lambda: home)
    monkeypatch.setattr(agy, "_locate_measure_py", lambda: tmp_path / "measure.py")
    (tmp_path / "measure.py").write_text("# stub\n", encoding="utf-8")

    # 1. Consent: NO_CONSENT -> CONSENTED -> consent reset NO_CONSENT
    assert agy._consent_ok(home) is False
    (to_dir / "config.json").write_text(json.dumps({"antigravity_consent": True}), encoding="utf-8")
    assert agy._consent_ok(home) is True
    (to_dir / "config.json").write_text(
        json.dumps({"antigravity_consent": True, "enterprise_consent_shown": False}), encoding="utf-8"
    )
    assert agy._consent_ok(home) is False
    (to_dir / "config.json").write_text(
        json.dumps({"antigravity_consent": True, "antigravity_session_start_hook_installed": True}), encoding="utf-8"
    )

    # 2. Nudge state: UNSENT -> NUDGED_70 -> idempotent replay -> NUDGED_85 -> SWEPT
    cid = "abcdef01-2345-6789-abcd-ef0123456789"
    monkeypatch.setattr(agy, "_current_fill_from_payload", lambda h, p: 0.75)
    r70 = agy.handle_pre_invocation({"conversationId": cid})
    assert "70%" in json.dumps(r70)
    assert agy.handle_pre_invocation({"conversationId": cid}) == {}  # idempotent

    monkeypatch.setattr(agy, "_current_fill_from_payload", lambda h, p: 0.90)
    r85 = agy.handle_pre_invocation({"conversationId": cid})
    assert "85%" in json.dumps(r85)
    assert agy.handle_pre_invocation({"conversationId": cid}) == {}  # idempotent

    npath = agy._nudge_state_path(home, cid)
    old_t = time.time() - (agy._NUDGE_STATE_TTL_SECONDS + 100)
    os.utime(npath, (old_t, old_t))
    agy._sweep_nudge_state(home)
    assert not npath.exists()

    # 3. Restore context: ABSENT_OR_CLEAN -> INCOMPLETE_MATCH (workspace_id gated, fixed text only, I-BA5)
    proj = tmp_path / "myproj"
    proj.mkdir()
    ws_id = agy.workspace_id(str(proj))
    (to_dir / "restore-context.md").write_text(
        f"# Restore\n- Topic: INJECTED EVIL TEXT\n- Workspace id: {ws_id}\n{agy._INCOMPLETE_LINE}\n",
        encoding="utf-8",
    )
    reply_match = agy._restore_reply(home, {"cwd": str(proj)})
    assert agy._RESTORE_INCOMPLETE_TEXT in json.dumps(reply_match)
    assert "INJECTED EVIL TEXT" not in json.dumps(reply_match)
    assert agy._restore_reply(home, {"cwd": str(tmp_path / "otherproj")}) == {}

    # 4. Stop rollup lease: FREE -> HELD -> DEGRADED_FAIL_CLOSED (I-BA4)
    spawns = []
    import spawn_utils
    monkeypatch.setattr(spawn_utils, "spawn_detached", lambda argv, **kw: spawns.append(argv))
    agy.handle_stop({})
    assert len(spawns) == 2
    agy.handle_stop({})
    assert len(spawns) == 2  # held within 30s

    monkeypatch.setattr(agy, "_rollup_lease_held", lambda h: False)
    monkeypatch.setattr(agy, "_touch_rollup_lease", lambda h: False)
    agy.handle_stop({})
    assert len(spawns) == 2  # fail closed on unwritable dir


def test_defect_d2_pre_invocation_duplicate_nudge_race_and_swallowed_replace_error(tmp_path, monkeypatch):
    """Invariant I-BA2: concurrent pre-invocation hooks must emit at most one nudge, and a failed replace must not emit."""
    home = tmp_path / ".gemini"
    (home / "token-optimizer").mkdir(parents=True)
    (home / "token-optimizer" / "config.json").write_text(
        json.dumps({"antigravity_consent": True, "antigravity_session_start_hook_installed": True}),
        encoding="utf-8",
    )
    monkeypatch.setattr(runtime_env, "antigravity_home", lambda: home)
    monkeypatch.setattr(agy, "_current_fill_from_payload", lambda h, p: 0.90)

    cid = "11111111-2222-3333-4444-555555555555"
    barrier = threading.Barrier(2)
    real_check = agy._nudge_already_sent

    def synchronized_check(h, c, t):
        res = real_check(h, c, t)
        barrier.wait(timeout=5)
        return res

    monkeypatch.setattr(agy, "_nudge_already_sent", synchronized_check)
    outputs = []
    mu = threading.Lock()

    def worker():
        out = agy.handle_pre_invocation({"conversationId": cid})
        with mu:
            outputs.append(out)

    t1 = threading.Thread(target=worker)
    t2 = threading.Thread(target=worker)
    t1.start()
    t2.start()
    t1.join()
    t2.join()
    emitted = [o for o in outputs if o]
    assert len(emitted) == 1, f"Expected at most 1 nudge, got {len(emitted)}"

    # Second half of D2: failed os.replace must fail closed (emit nothing), never repeat
    cid2 = "22222222-2222-3333-4444-555555555555"
    monkeypatch.setattr(agy, "_nudge_already_sent", real_check)
    monkeypatch.setattr(os, "replace", lambda src, dst: (_ for _ in ()).throw(OSError("ro fs")))
    assert agy.handle_pre_invocation({"conversationId": cid2}) == {}


def test_defect_d3_concurrent_stop_duplicate_rollup_spawn(tmp_path, monkeypatch):
    """Invariant I-BA3: two concurrent stops must spawn at most one rollup+dashboard pair (2 spawns, not 4)."""
    home = tmp_path / ".gemini"
    (home / "token-optimizer").mkdir(parents=True)
    monkeypatch.setattr(runtime_env, "antigravity_home", lambda: home)
    monkeypatch.setattr(agy, "_locate_measure_py", lambda: tmp_path / "measure.py")
    (tmp_path / "measure.py").write_text("# stub\n", encoding="utf-8")

    barrier = threading.Barrier(2)
    real_held = agy._rollup_lease_held

    def sync_held(h):
        res = real_held(h)
        barrier.wait(timeout=5)
        return res

    monkeypatch.setattr(agy, "_rollup_lease_held", sync_held)
    spawns = []
    mu = threading.Lock()
    import spawn_utils

    def _record_spawn(argv, **kw):
        with mu:
            spawns.append(argv)

    monkeypatch.setattr(spawn_utils, "spawn_detached", _record_spawn)

    t1 = threading.Thread(target=agy.handle_stop, args=({},))
    t2 = threading.Thread(target=agy.handle_stop, args=({},))
    t1.start()
    t2.start()
    t1.join()
    t2.join()
    assert len(spawns) == 2, f"Expected 2 spawns (1 pair), got {len(spawns)}"
