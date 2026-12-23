"""State-machine tests for Settings Write & Hook Provenance (settings-write)."""
from __future__ import annotations

import json
import os
import sys
import threading
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "skills" / "token-optimizer" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import hook_provenance  # noqa: E402
import measure  # noqa: E402


def test_reachability_provenance_ledger_all_states(tmp_path):
    """Drive hook_provenance through MISSING -> OK -> QUEUED -> CORRUPT -> UNREADABLE -> OK."""
    ledger = tmp_path / "settings_heal" / "hook_provenance.json"
    settings = tmp_path / "settings.json"
    settings.write_text("{}", encoding="utf-8")

    # 1. MISSING
    data, status = hook_provenance.load_ledger(ledger)
    assert status == "missing"
    assert data["version"] == hook_provenance.LEDGER_VERSION

    # 2. MISSING -> OK via record_contexts (idempotent replay)
    ctx = ("PreToolUse", "Read", "command", "python3 /opt/to/read_cache.py --quiet")
    assert hook_provenance.record_contexts(ledger, settings, [ctx], "test") is True
    assert hook_provenance.record_contexts(ledger, settings, [ctx], "test") is True
    data, status = hook_provenance.load_ledger(ledger)
    assert status == "ok"
    key = hook_provenance.settings_key(settings)
    assert len(data["contexts"][key]) == 1

    # Provenance proves exact tuple, rejects same command under different event (I-SW2)
    prov = hook_provenance.Provenance(ledger, settings, (), (), darwin=False)
    assert prov.proof(ctx[3], ctx[:3]) == "ledger"
    assert prov.proof(ctx[3], ("PostToolUse", "Read", "command")) is None

    # 3. QUEUED when .flock is held -> later merged on next _update (I-SW4)
    ctx2 = ("Stop", "", "command", "python3 /opt/to/stop_runner.py")
    assert hook_provenance._queue(
        ledger, "contexts", key,
        {hook_provenance.context_digest(ctx2): {"source": "q", "ts": 1, "cmd": hook_provenance.command_digest(ctx2[3])}},
    ) is True
    assert hook_provenance.has_pending(ledger) is True
    written, reset = hook_provenance._update(ledger, lambda d: False)
    assert written is True and reset is False
    assert hook_provenance.has_pending(ledger) is False
    prov2 = hook_provenance.Provenance(ledger, settings, (), (), darwin=False)
    assert prov2.proof(ctx2[3], ctx2[:3]) == "ledger"

    # 4. CORRUPT -> moved aside on next _update and rebuilt cleanly
    ledger.write_text("{corrupt-json", encoding="utf-8")
    _, status = hook_provenance.load_ledger(ledger)
    assert status == "corrupt"
    written, reset = hook_provenance._update(ledger, lambda d: False)
    assert written is True and reset is True
    assert list(ledger.parent.glob("hook_provenance.json.corrupt-*"))
    _, status = hook_provenance.load_ledger(ledger)
    assert status == "ok"

    # 5. UNREADABLE (foreign schema version) -> never overwritten (I-SW5)
    ledger.write_text(json.dumps({"version": 999, "files": {}}), encoding="utf-8")
    _, status = hook_provenance.load_ledger(ledger)
    assert status == "unreadable"
    written, reset = hook_provenance._update(ledger, lambda d: True)
    assert written is False and reset is False
    assert json.loads(ledger.read_text(encoding="utf-8"))["version"] == 999


def test_settings_write_guard_and_symlink_preservation(tmp_path, monkeypatch):
    """Drive settings-write through LEASE_HELD -> COMMITTED -> REFUSED -> IDENTITY_CHANGED."""
    real_settings = tmp_path / "dotfiles" / "settings.json"
    real_settings.parent.mkdir(parents=True)
    real_settings.write_text(json.dumps({"userKey": "keep", "hooks": {}}) + "\n", encoding="utf-8")
    link_settings = tmp_path / ".claude" / "settings.json"
    link_settings.parent.mkdir(parents=True)
    link_settings.symlink_to(real_settings)

    monkeypatch.setattr(measure, "SETTINGS_PATH", link_settings)
    monkeypatch.setattr(measure, "_SETTINGS_LOCK_PATH", link_settings.parent / ".settings.lock")
    monkeypatch.setattr(measure, "CLAUDE_DIR", link_settings.parent)
    # An earlier test may have read its own settings file and left that path behind.
    monkeypatch.setattr(measure, "_SETTINGS_WRITE_READ_STATE", threading.local())

    # 1. Valid additive write commits through symlink without detaching it (I-SW3)
    ok = measure._write_settings_atomic({"userKey": "keep", "hooks": {}, "added": 1}, user_initiated=True)
    assert ok is True
    assert link_settings.is_symlink()
    assert json.loads(real_settings.read_text(encoding="utf-8"))["added"] == 1

    # 2. REFUSED on unapproved key loss (I-SW1)
    refused = measure._write_settings_atomic({"hooks": {}}, user_initiated=True)
    assert refused is False
    assert json.loads(real_settings.read_text(encoding="utf-8"))["userKey"] == "keep"

    # 3. IDENTITY_CHANGED aborts replace when expect_identity mismatches
    with measure._settings_lock(user_initiated=True) as held:
        assert held is True
        ok_id = measure._write_settings_atomic_locked(
            {"userKey": "keep", "hooks": {}, "added": 2},
            expect_identity=(0, 0, 0),
        )
        assert ok_id is False
        assert measure._SETTINGS_WRITE_READ_STATE.identity_changed is True
    assert json.loads(real_settings.read_text(encoding="utf-8"))["added"] == 1


def test_provenance_concurrent_writers_lose_no_records(tmp_path):
    """Two concurrent writers to hook_provenance preserve both records (direct or via .pending)."""
    ledger = tmp_path / "settings_heal" / "hook_provenance.json"
    settings = tmp_path / "settings.json"
    settings.write_text("{}", encoding="utf-8")
    barrier = threading.Barrier(2)
    c1 = ("PreToolUse", "Read", "command", "cmd-one")
    c2 = ("PreToolUse", "Bash", "command", "cmd-two")

    def run_rec(ctx):
        barrier.wait(timeout=5)
        hook_provenance._contexts_status(ledger, settings, [ctx], "race")

    t1 = threading.Thread(target=run_rec, args=(c1,))
    t2 = threading.Thread(target=run_rec, args=(c2,))
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    # Drain any queued record
    hook_provenance._update(ledger, lambda d: False)
    prov = hook_provenance.Provenance(ledger, settings, (), (), darwin=False)
    assert prov.proof(c1[3], c1[:3]) == "ledger"
    assert prov.proof(c2[3], c2[:3]) == "ledger"


def test_defect_d14_settings_atomic_write_omits_fsync(tmp_path, monkeypatch):
    """Crash consistency invariant: atomic replace must fsync temp file before rename (and parent dir after)."""
    claude_dir = tmp_path / ".claude"
    claude_dir.mkdir()
    settings = claude_dir / "settings.json"
    settings.write_text(json.dumps({"userKey": "keep", "hooks": {}}), encoding="utf-8")
    monkeypatch.setattr(measure, "CLAUDE_DIR", claude_dir)
    monkeypatch.setattr(measure, "SETTINGS_PATH", settings)
    monkeypatch.setattr(measure, "SNAPSHOT_DIR", tmp_path / "snap")

    fsync_calls = []
    real_fsync = os.fsync

    def spy_fsync(fd):
        fsync_calls.append(fd)
        return real_fsync(fd)

    with measure._settings_lock(user_initiated=True) as held:
        assert held is True
        monkeypatch.setattr(os, "fsync", spy_fsync)
        ok = measure._write_settings_atomic_locked({"userKey": "keep", "hooks": {}, "durability": 1})
        monkeypatch.setattr(os, "fsync", real_fsync)
    assert ok is True
    # Windows cannot open a folder to sync it; the file itself still has to be synced.
    expected = 1 if os.name == "nt" else 2
    assert len(fsync_calls) >= expected, (
        f"Expected fsync on temp file + parent dir around os.replace, got {len(fsync_calls)} calls"
    )

    # Also verify fsync on codex_io.atomic_write, _write_config_flag, _write_checkpoint_atomic, and next_actions._write
    import codex_io
    from _measure import next_actions
    for label, fn in (
        ("codex_io.atomic_write", lambda: codex_io.atomic_write(tmp_path / "codex.toml", "a = 1\n")),
        ("_write_checkpoint_atomic", lambda: (
            monkeypatch.setattr(measure, "CHECKPOINT_DIR", tmp_path / "cp"),
            measure._write_checkpoint_atomic(tmp_path / "cp" / "c.md", "# ok\n"),
        )),
        ("next_actions._write", lambda: next_actions._write(tmp_path / "na.json", {"ok": True})),
    ):
        fsync_calls.clear()
        monkeypatch.setattr(os, "fsync", spy_fsync)
        try:
            fn()
        finally:
            monkeypatch.setattr(os, "fsync", real_fsync)
        assert len(fsync_calls) >= expected, f"{label} expected >={expected} fsync calls, got {len(fsync_calls)}"
