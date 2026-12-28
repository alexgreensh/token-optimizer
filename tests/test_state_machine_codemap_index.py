"""State-machine tests for Codemap Index & Hint Gate (codemap-index)."""
from __future__ import annotations

import os
import sqlite3
import sys
import threading
import time
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "skills" / "token-optimizer" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import codemap_hint  # noqa: E402
import codemap_index  # noqa: E402
import plugin_env  # noqa: E402
import spawn_utils  # noqa: E402


@pytest.fixture(autouse=True)
def _hermetic_codemap_env(tmp_path, monkeypatch):
    """Keep sys.modules and HOME hermetic against earlier tests that pop/reload shared modules."""
    monkeypatch.syspath_prepend(str(SCRIPTS_DIR))
    monkeypatch.setenv("HOME", str(tmp_path))
    for name, mod in (
        ("plugin_env", plugin_env),
        ("spawn_utils", spawn_utils),
        ("codemap_index", codemap_index),
        ("codemap_hint", codemap_hint),
    ):
        monkeypatch.setitem(sys.modules, name, mod)


def _make_project(tmp_path: Path) -> Path:
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
    (proj / "app.py").write_text("def greet(name: str) -> str:\n    return f'hi {name}'\n", encoding="utf-8")
    return proj


def test_reachability_all_named_states_and_idempotency(tmp_path, monkeypatch):
    """Drive INDEX_ABSENT -> BUILDING -> INDEX_COMPLETE -> HINT_UNSENT -> HINT_SENT_DEDUPED -> LEGACY_CLEANUP_DUE -> COOLDOWN."""
    snap = tmp_path / "snap"
    snap.mkdir()
    monkeypatch.setenv("TOKEN_OPTIMIZER_SNAPSHOT_DIR", str(snap))
    monkeypatch.setenv("TOKEN_OPTIMIZER_CODEMAP", "1")
    monkeypatch.setenv("TOKEN_OPTIMIZER_CODEMAP_HINT", "1")
    monkeypatch.setattr(plugin_env, "resolve_snapshot_dir", lambda: snap)

    proj = _make_project(tmp_path)
    db = codemap_index.index_path(proj)
    lock = db.with_suffix(".building")

    # 1. INDEX_ABSENT -> warm_index transitions to BUILDING and spawns detached indexer
    spawns = []
    monkeypatch.setattr(spawn_utils, "spawn_detached", lambda argv, **kw: spawns.append(argv) or object())
    assert not db.exists()
    assert codemap_hint.warm_index(proj) is True
    assert lock.exists() and len(spawns) == 1

    # 2. BUILDING (fresh lock) -> second warm_index suppresses duplicate spawn
    assert codemap_hint.warm_index(proj) is False
    assert len(spawns) == 1

    # 3. INDEX_COMPLETE via real codemap_index.open_synced
    lock.unlink(missing_ok=True)
    codemap_index.open_synced(proj).close()
    assert db.is_file()
    assert codemap_hint.warm_index(proj) is True
    assert len(spawns) == 1  # already complete -> no respawn

    # 4. HINT_UNSENT -> HINT_SENT_DEDUPED -> idempotent replay emits ""
    # Byte-stable hint contract (savings/cache2): uses `<path>` instead of a
    # per-project filename so SessionStart/SubagentStart prefixes stay identical.
    hook_in = {"cwd": str(proj), "session_id": "sess_cm_001"}
    h1 = codemap_hint.session_text(hook_in)
    assert "Code map:" in h1 and "codemap.py" in h1 and "outline <path>" in h1
    # Replay same session_id -> empty (atomic O_CREAT|O_EXCL dedup marker)
    h2 = codemap_hint.session_text(hook_in)
    assert h2 == ""

    # Skipped agent type receives None
    assert codemap_hint.subagent_payload({**hook_in, "session_id": "sess_cm_002", "agent_type": "web-fetch"}) is None

    # 5. LEGACY_CLEANUP_DUE -> removes aged schema=2 DB, preserves fresh DB -> LEGACY_CLEANUP_COOLDOWN
    old_db = db.parent / "0123456789abcdef.db"
    conn = sqlite3.connect(str(old_db))
    conn.execute("CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT)")
    conn.execute("INSERT INTO meta VALUES ('schema', '2')")
    conn.commit()
    conn.close()
    old_t = time.time() - (codemap_hint.OLD_INDEX_AGE_S + 3600)
    os.utime(old_db, (old_t, old_t))

    if os.name == "nt":
        pytest.skip("the daily cleanup needs fcntl and O_NOFOLLOW, so it has never run on Windows")
    codemap_hint.cleanup_old_indexes_daily()
    assert not old_db.exists()
    assert db.exists()
    assert (db.parent / ".legacy-cleanup-timestamp").exists()

    # Cooldown prevents re-running within 24h
    old_db2 = db.parent / "fedcba9876543210.db"
    conn2 = sqlite3.connect(str(old_db2))
    conn2.execute("CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT)")
    conn2.execute("INSERT INTO meta VALUES ('schema', '2')")
    conn2.commit()
    conn2.close()
    os.utime(old_db2, (old_t, old_t))
    codemap_hint.cleanup_old_indexes_daily()
    assert old_db2.exists()  # still in 24h cooldown


def test_invalid_transitions_and_corrupt_index_recovery(tmp_path, monkeypatch):
    """Home/root/no-code dirs are skipped; corrupt index DB is discarded safely only under codemap/."""
    snap = tmp_path / "snap"
    snap.mkdir()
    monkeypatch.setenv("TOKEN_OPTIMIZER_SNAPSHOT_DIR", str(snap))
    monkeypatch.setattr(plugin_env, "resolve_snapshot_dir", lambda: snap)

    # Root and home and non-code dir never resolve as a project root
    assert codemap_hint._project_root("") is None
    assert codemap_hint._project_root("/") is None
    empty_dir = tmp_path / "empty_dir"
    empty_dir.mkdir()
    assert codemap_hint._project_root(str(empty_dir)) is None

    # _discard_index_file refuses paths outside codemap/ or non-.db
    outside = tmp_path / "important.db"
    outside.write_bytes(b"keep")
    codemap_index._discard_index_file(outside)
    assert outside.exists()

    # Corrupt index inside codemap/ is rebuilt cleanly by open_synced()
    proj = _make_project(tmp_path)
    db = codemap_index.index_path(proj)
    db.parent.mkdir(parents=True, exist_ok=True)
    db.write_bytes(b"corrupt-sqlite-header")
    codemap_index.open_synced(proj).close()
    conn = sqlite3.connect(str(db))
    row = conn.execute("SELECT v FROM meta WHERE k='complete'").fetchone()
    conn.close()
    assert row and row[0] == "1"


def test_defect_d15_warm_index_concurrent_duplicate_spawn(tmp_path, monkeypatch):
    """Invariant I-CM1: two concurrent warm_index() calls on an absent index must spawn at most 1 background build."""
    snap = tmp_path / "snap"
    snap.mkdir()
    monkeypatch.setenv("TOKEN_OPTIMIZER_SNAPSHOT_DIR", str(snap))
    monkeypatch.setattr(plugin_env, "resolve_snapshot_dir", lambda: snap)
    proj = _make_project(tmp_path)

    barrier = threading.Barrier(2)
    real_exists = Path.exists

    def sync_exists(self):
        res = real_exists(self)
        if self.suffix == ".building":
            barrier.wait(timeout=5)
        return res

    monkeypatch.setattr(Path, "exists", sync_exists)
    spawns = []
    mu = threading.Lock()

    def record_spawn(argv, **kw):
        with mu:
            spawns.append(argv)
        return object()

    monkeypatch.setattr(spawn_utils, "spawn_detached", record_spawn)

    t1 = threading.Thread(target=codemap_hint.warm_index, args=(proj,))
    t2 = threading.Thread(target=codemap_hint.warm_index, args=(proj,))
    t1.start()
    t2.start()
    t1.join(timeout=5)
    t2.join(timeout=5)
    assert len(spawns) == 1, f"Expected at most 1 indexer spawn, got {len(spawns)}"


def test_defect_d16_failed_spawn_leaks_building_lock(tmp_path, monkeypatch):
    """Invariant I-CM2 (Liveness): if spawn_detached fails (returns None), warm_index must unlink .building so the next hook can retry."""
    snap = tmp_path / "snap"
    snap.mkdir()
    monkeypatch.setenv("TOKEN_OPTIMIZER_SNAPSHOT_DIR", str(snap))
    monkeypatch.setattr(plugin_env, "resolve_snapshot_dir", lambda: snap)
    proj = _make_project(tmp_path)

    db = codemap_index.index_path(proj)
    lock = db.with_suffix(".building")

    monkeypatch.setattr(spawn_utils, "spawn_detached", lambda argv, **kw: None)
    assert codemap_hint.warm_index(proj) is False
    assert not lock.exists(), "Failed spawn leaked .building lock, blocking retries for 300s"
