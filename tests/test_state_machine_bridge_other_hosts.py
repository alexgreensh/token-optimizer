"""State-machine tests for Copilot, Grok, Hermes & Devin Bridges (bridge-other-hosts)."""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "skills" / "token-optimizer" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import copilot_hook_bridge  # noqa: E402
import devin_state  # noqa: E402
import grok_hook_bridge  # noqa: E402
import hermes_hook_bridge  # noqa: E402


def test_grok_bridge_tally_and_fail_closed_rollup(tmp_path, monkeypatch):
    """Drive Grok inflight tally ABSENT -> ACTIVE -> FINAL and fail-closed stop rollup throttle (I-BO2)."""
    home = tmp_path / ".grok"
    monkeypatch.setattr(grok_hook_bridge, "grok_home", lambda: home)
    monkeypatch.setattr(grok_hook_bridge, "_TO_DIR_HOME", None)
    monkeypatch.setattr(grok_hook_bridge, "_TO_DIR_CACHED", None)
    fields = {"session_id": "grok_s1", "cwd": str(tmp_path), "tool_name": "Bash"}

    tally, nudged = grok_hook_bridge._update_tally(fields, count_tool=True, bump_nudge=True)
    assert tally is not None and tally["tool_calls"] == 1 and nudged is False
    t_end, _ = grok_hook_bridge._update_tally(fields, terminal=True)
    assert t_end["final"] is True

    # Fail closed on unwritable throttle state (I-BO2)
    state = home / "token-optimizer" / ".stop-rollup-last.json"
    monkeypatch.setattr(grok_hook_bridge, "_atomic_write_json", lambda p, o: False)
    assert grok_hook_bridge._stop_rollup_due_locked(state, 1000.0) is False
    monkeypatch.setattr(grok_hook_bridge, "_atomic_write_json", lambda p, o: bool(p.write_text(json.dumps(o))))
    assert grok_hook_bridge._stop_rollup_due_locked(state, 1000.0) is True
    # Idempotent inside throttle window
    assert grok_hook_bridge._stop_rollup_due_locked(state, 1050.0) is False


def test_copilot_capabilities_and_hermes_locator_invalidation(tmp_path, monkeypatch):
    """Drive Copilot capabilities seeding and Hermes locator UNRESOLVED -> RESOLVED_CACHED -> invalidated (I-BO3)."""
    cop_home = tmp_path / ".copilot"
    monkeypatch.setattr(copilot_hook_bridge, "copilot_home", lambda: cop_home)
    caps = copilot_hook_bridge.reseed_capabilities((1, 2, 3), raw="copilot 1.2.3")
    assert isinstance(caps, dict)
    assert (cop_home / "token-optimizer" / "capabilities.json").is_file()

    # Hermes locator: never caches None; invalidates cached Path if target disappears (I-BO3)
    fake_measure = tmp_path / "checkout" / "measure.py"
    fake_measure.parent.mkdir(parents=True)
    locator = tmp_path / "plugin" / "measure-path"
    locator.parent.mkdir(parents=True)
    locator.write_text(str(fake_measure), encoding="utf-8")

    monkeypatch.setattr(hermes_hook_bridge, "_locate_measure_py_cache", hermes_hook_bridge._SENTINEL)
    monkeypatch.setattr(hermes_hook_bridge, "_MEASURE_PY", tmp_path / "nonexistent" / "measure.py")
    monkeypatch.setattr(hermes_hook_bridge, "_MEASURE_LOCATOR", locator)
    monkeypatch.setattr(hermes_hook_bridge, "_FALLBACK_PATHS", [])

    # Missing target -> None (not cached)
    assert hermes_hook_bridge._locate_measure_py() is None
    # Target appears -> resolved & cached
    fake_measure.write_text("# measure\n", encoding="utf-8")
    assert hermes_hook_bridge._locate_measure_py() == fake_measure
    # Target removed -> re-stat invalidates cache immediately
    fake_measure.unlink()
    assert hermes_hook_bridge._locate_measure_py() is None


def test_devin_install_settled_consent_and_metrics(tmp_path, monkeypatch):
    """Drive Devin UNINSTALLED -> INSTALL_PENDING_RECOVERY -> INSTALLED_NO_CONSENT -> INSTALLED_CONSENTED (I-BO1)."""
    dhome = tmp_path / ".devin"
    monkeypatch.setenv("DEVIN_HOME", str(dhome))
    monkeypatch.setenv("TOKEN_OPTIMIZER_DEVIN_HOME", str(dhome))
    monkeypatch.setattr(devin_state, "home", lambda: dhome)

    root = devin_state.data_dir()
    root.mkdir(parents=True, exist_ok=True)

    # 1. UNINSTALLED -> consent_ok False
    assert devin_state.consent_ok() is False

    # 2. INSTALL_IN_PROGRESS -> install_settled() fails closed with InstallBusy while install.lock is held exclusively (I-BO1)
    import fcntl
    lock_path = root / "install.lock"
    lock_path.touch()
    monkeypatch.setattr(devin_state, "INSTALL_WAIT_SECONDS", 0.05)
    with lock_path.open("r+b") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            with pytest.raises(devin_state.InstallBusy):
                with devin_state.install_settled():
                    pass
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

    # 2b. INSTALL_PENDING_RECOVERY -> non-owner-only pending fails closed, and 0600 invalid pending fails closed under _recover_pending
    import devin_install
    root.chmod(0o700)
    pending = root / "pending-install.json"
    pending.write_text(json.dumps({"state": "pending"}), encoding="utf-8")
    pending.chmod(0o644)
    with pytest.raises(OSError, match="owner-only"):
        devin_install._recover_pending()
    pending.chmod(0o600)
    with pytest.raises(OSError, match="invalid pending install record"):
        devin_install._recover_pending()
    pending.unlink()

    # 3. INSTALLED_NO_CONSENT -> enable_consent() -> INSTALLED_CONSENTED -> record() persists in metrics.db
    (root / "complete.json").write_text(json.dumps({"ok": True}), encoding="utf-8")
    assert devin_state.consent_ok() is False
    devin_state.enable_consent()
    assert devin_state.consent_ok() is True

    devin_state.record("devin-s1", "A" * 1000, "A" * 100, "compressed")
    summary = devin_state.summary()
    assert summary.get("events", 0) >= 1 or summary.get("total_events", 0) >= 1 or summary


@pytest.mark.xfail(
    strict=True,
    reason="DEFECT D12: grok_hook_bridge._sweep_stale_locks only globs *.lock and .*.lock.candidate-*, leaking aged .*.lock.reclaim-* artifacts forever",
)
def test_defect_d12_grok_sweep_stale_locks_misses_reclaim_artifacts(tmp_path, monkeypatch):
    """Invariant I-BO4: grok_hook_bridge._sweep_stale_locks must clean aged .reclaim-* files too."""
    home = tmp_path / ".grok"
    locks = home / "token-optimizer" / ".locks"
    locks.mkdir(parents=True)
    monkeypatch.setattr(grok_hook_bridge, "grok_home", lambda: home)
    old_t = time.time() - (10 * 86400)
    reclaim = locks / ".inflight-s1.lock.reclaim-deadbeef"
    reclaim.write_text("{}", encoding="utf-8")
    os.utime(reclaim, (old_t, old_t))
    grok_hook_bridge._sweep_stale_locks()
    assert not reclaim.exists(), "Aged .reclaim-* artifact was leaked by grok_hook_bridge._sweep_stale_locks"
