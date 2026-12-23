"""State-machine tests for Config Cache & Guarded Config Mutation (config-cache)."""
from __future__ import annotations

import json
import os
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "skills" / "token-optimizer" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from _measure import config_cache  # noqa: E402
import measure  # noqa: E402


def test_reachability_all_named_states(tmp_path):
    """Drive config_cache through EMPTY -> CACHED_FRESH -> INVALIDATED -> ON_DISK_CORRUPT -> UNSUPPORTED."""
    config_cache.clear()
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"mode": "warn"}), encoding="utf-8")

    # 1. EMPTY -> CACHED_FRESH
    first = config_cache.read(cfg, json)
    assert first == {"mode": "warn"}

    # Invariant I-CC1: deepcopy isolation
    first["mode"] = "mutated-by-caller"
    assert config_cache.read(cfg, json) == {"mode": "warn"}

    # 2. Size change -> cache miss -> refreshed CACHED_FRESH
    cfg.write_text(json.dumps({"mode": "ask", "extra": 12345}), encoding="utf-8")
    assert config_cache.read(cfg, json) == {"mode": "ask", "extra": 12345}

    # 3. INVALIDATED via clear()
    config_cache.clear()
    assert config_cache.read(cfg, json) == {"mode": "ask", "extra": 12345}

    # 4. ON_DISK_CORRUPT -> read fails open to {} and clears cache
    cfg.write_text("{broken", encoding="utf-8")
    assert config_cache.read(cfg, json) == {}

    # 5. approval_path rejects corrupt JSON, non-dict JSON, duplicate keys, and symlinks (I-CC4)
    facade = SimpleNamespace(CONFIG_PATH=cfg)
    with pytest.raises(ValueError):
        config_cache.approval_path(facade)

    cfg.write_text("[1, 2, 3]", encoding="utf-8")
    with pytest.raises(config_cache.Changed):
        config_cache.approval_path(facade)

    cfg.write_text('{"a": 1, "a": 2}', encoding="utf-8")
    with pytest.raises(ValueError):
        config_cache.approval_path(facade)

    real = tmp_path / "real.json"
    real.write_text('{"a": 1}', encoding="utf-8")
    cfg.unlink()
    cfg.symlink_to(real)
    with pytest.raises(config_cache.Changed):
        config_cache.approval_path(facade)


def test_concurrency_config_flag_writes_preserve_both_keys(tmp_path, monkeypatch):
    """Two sequential/concurrent _write_config_flag calls under .config.lease do not corrupt JSON."""
    cfg_dir = tmp_path / "cfg"
    cfg_path = cfg_dir / "config.json"
    monkeypatch.setattr(measure, "CONFIG_DIR", cfg_dir)
    monkeypatch.setattr(measure, "CONFIG_PATH", cfg_path)
    monkeypatch.setattr(measure, "_CONFIG_LOCK_PATH", cfg_dir / ".config.lock")
    config_cache.clear()

    # Idempotent replay
    measure._write_config_flag("flag_a", True)
    measure._write_config_flag("flag_a", True)
    assert json.loads(cfg_path.read_text(encoding="utf-8")) == {"flag_a": True}

    # A writer that waits longer than 75 ms gives up and says so. This is about the merge, so nobody gives up.
    lease = measure.lease_lock
    monkeypatch.setattr(measure, "lease_lock", lambda *a, **kw: lease(*a, **{**kw, "acquire_timeout": 30}))
    barrier = threading.Barrier(2)

    def writer(k, v):
        barrier.wait(timeout=5)
        measure._write_config_flag(k, v)

    t1 = threading.Thread(target=writer, args=("k1", 1))
    t2 = threading.Thread(target=writer, args=("k2", 2))
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    data = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    assert data["flag_a"] is True
    assert data.get("k1") == 1 and data.get("k2") == 2


def test_defect_d4_stale_read_on_same_size_same_mtime_atomic_replace(tmp_path):
    """Invariant I-CC2: a reader starting after an atomic os.replace must observe the new content."""
    config_cache.clear()
    cfg = tmp_path / "config.json"
    cfg.write_text('{"a":1}', encoding="utf-8")
    st = cfg.stat()
    assert config_cache.read(cfg, json) == {"a": 1}

    # Atomic replace with same byte length and same mtime_ns (different inode!)
    tmp_file = tmp_path / ".new-config.json"
    tmp_file.write_text('{"a":2}', encoding="utf-8")
    os.utime(tmp_file, ns=(st.st_atime_ns, st.st_mtime_ns))
    os.replace(tmp_file, cfg)
    assert cfg.stat().st_ino != st.st_ino

    assert config_cache.read(cfg, json) == {"a": 2}


def test_defect_d5_write_config_flag_corrupt_clobber_and_invalid_utf8(tmp_path, monkeypatch):
    """Invariant I-CC3: _write_config_flag must never clobber a damaged or non-UTF-8 config.json."""
    cfg_dir = tmp_path / "cfg"
    cfg_path = cfg_dir / "config.json"
    cfg_dir.mkdir(parents=True)
    monkeypatch.setattr(measure, "CONFIG_DIR", cfg_dir)
    monkeypatch.setattr(measure, "CONFIG_PATH", cfg_path)
    monkeypatch.setattr(measure, "_CONFIG_LOCK_PATH", cfg_dir / ".config.lock")
    config_cache.clear()

    # Case 1: invalid UTF-8 bytes raise UnicodeDecodeError (existing contract) and leave file untouched
    bad_utf8 = b"\xff\xfe{invalid-utf8"
    cfg_path.write_bytes(bad_utf8)
    with pytest.raises(UnicodeDecodeError):
        measure._write_config_flag("last_hook_heal_check", 999)
    assert cfg_path.read_bytes() == bad_utf8

    # Case 2: damaged JSON with an existing opt-out must NOT be silently overwritten with {}
    damaged = '{"enterprise_consent_shown": false, "keepwarm_consent": "declined",'
    cfg_path.write_text(damaged, encoding="utf-8")
    assert measure._write_config_flag("last_hook_heal_check", 999) is False
    assert cfg_path.read_text(encoding="utf-8") == damaged

    # Case 3: non-dict JSON must NOT be silently overwritten with {}
    non_dict = '[1, 2, 3]'
    cfg_path.write_text(non_dict, encoding="utf-8")
    assert measure._write_config_flag("last_hook_heal_check", 999) is False
    assert cfg_path.read_text(encoding="utf-8") == non_dict
