"""State-machine tests for Tool-Result Archive & Retention (tool-archive)."""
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

import archive_result  # noqa: E402
import archive_retention  # noqa: E402


def _patch_snapshot(monkeypatch, snap: Path) -> None:
    monkeypatch.setenv("TOKEN_OPTIMIZER_SNAPSHOT_DIR", str(snap))
    monkeypatch.setattr(archive_result, "SNAPSHOT_DIR", snap)
    monkeypatch.setattr(archive_result, "TRENDS_DB", snap / "trends.db")


def test_reachability_all_named_states_and_redaction(tmp_path, monkeypatch):
    """Drive ABSENT -> ACTIVE (PROTECTED + UNREFERENCED) -> INACTIVE -> EXPIRED -> PRUNED, plus redaction & conflict."""
    snap = tmp_path / "snap"
    _patch_snapshot(monkeypatch, snap)
    sid = "sess_ta_001"
    sdir = snap / "tool-archive" / sid

    # 1. ABSENT
    assert not sdir.exists()

    # 2. ACTIVE + PROTECTED with credential redaction (I-TA1, I-TA6)
    secret = "sk-ant-api03-AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    key = archive_result.archive_original(
        f"header\n{secret}\nbody", sid, "key_prot_1", "Read", quiet=True
    )
    assert key == "key_prot_1"
    assert sdir.is_dir()
    entry_path = sdir / "key_prot_1.json"
    assert entry_path.is_file()
    raw_disk = entry_path.read_text(encoding="utf-8")
    assert secret not in raw_disk
    assert archive_retention.classify_entry_protection(entry_path) == "protected"
    assert (sdir / ".active").is_file()
    assert (sdir / "manifest.jsonl").is_file()

    # 3. Idempotent replay with identical content succeeds; conflicting content declines (I-TA2)
    assert archive_result.archive_original(
        f"header\n{secret}\nbody", sid, "key_prot_1", "Read", quiet=True
    ) == "key_prot_1"
    assert archive_result.archive_original(
        "COMPLETELY DIFFERENT BODY", sid, "key_prot_1", "Read", quiet=True
    ) is None
    assert "COMPLETELY DIFFERENT BODY" not in entry_path.read_text(encoding="utf-8")

    # 4. UNREFERENCED entry is pruned under cap/age while PROTECTED entry survives (I-TA2, I-TA5)
    unprot = sdir / "key_unprot_1.json"
    unprot.write_text(archive_retention.serialize_entry(
        {"tool_name": "Bash", "tool_use_id": "key_unprot_1"}, "old body", protected=False
    ), encoding="utf-8")
    with (sdir / "manifest.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"tool_use_id": "key_unprot_1", "tool_name": "Bash"}) + "\n")
    old_ts = time.time() - (48 * 3600)
    os.utime(unprot, (old_ts, old_ts))

    archive_retention.prune_session_entries(sdir, cutoff=time.time() - 3600)
    assert not unprot.exists()
    assert entry_path.exists()
    manifest_ids = [json.loads(line)["tool_use_id"] for line in (sdir / "manifest.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    assert "key_unprot_1" not in manifest_ids
    assert "key_prot_1" in manifest_ids

    # 5. INACTIVE + EXPIRED -> PRUNED by cleanup_old_archives
    os.utime(sdir / ".active", (old_ts, old_ts))
    os.utime(sdir, (old_ts, old_ts))
    assert archive_retention.session_is_active(sdir) is False
    removed = archive_result.cleanup_old_archives(max_age_hours=24)
    assert removed == 1
    assert not sdir.exists()


def test_invalid_key_and_symlink_protection(tmp_path, monkeypatch):
    """Invariant I-TA4: invalid keys and symlinked paths are rejected cleanly."""
    snap = tmp_path / "snap"
    _patch_snapshot(monkeypatch, snap)
    assert archive_result.archive_original("data", "sess_bad", "../escape", "Read", quiet=True) is None
    assert archive_result.archive_original("data", "../bad_sid", "valid_key", "Read", quiet=True) is None

    sdir = snap / "tool-archive" / "sess_sym"
    sdir.mkdir(parents=True)
    target = tmp_path / "victim.json"
    target.write_text("victim", encoding="utf-8")
    (sdir / "sym_key.json").symlink_to(target)
    assert archive_retention.entry_conflict_status(sdir / "sym_key.json", "x", tool_name="Read") == "unsafe"
    assert archive_result.archive_original("overwrite", "sess_sym", "sym_key", "Read", quiet=True) is None
    assert target.read_text(encoding="utf-8") == "victim"


def test_crash_and_concurrency_two_writers_same_session(tmp_path, monkeypatch):
    """Two concurrent archive writers in one session serialize via LeaseLock without corrupting manifest."""
    snap = tmp_path / "snap"
    _patch_snapshot(monkeypatch, snap)
    sid = "sess_ta_race"
    barrier = threading.Barrier(2)
    results = []

    def writer(idx):
        barrier.wait(timeout=5)
        res = archive_result.archive_original(f"payload-{idx}", sid, f"key_{idx}", "Read", quiet=True)
        results.append(res)

    t1 = threading.Thread(target=writer, args=(1,))
    t2 = threading.Thread(target=writer, args=(2,))
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    # At least one succeeds; every key returned resolves on disk and manifest parses cleanly
    assert any(r is not None for r in results)
    for k in results:
        if k is not None:
            assert archive_result.archive_entry_exists(sid, k) is True
    manifest = snap / "tool-archive" / sid / "manifest.jsonl"
    for line in manifest.read_text(encoding="utf-8").splitlines():
        if line.strip():
            assert isinstance(json.loads(line), dict)
