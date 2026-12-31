"""A process killed while it clears an old lock must not block that lock for good (5.13.93)."""
import hashlib
import importlib.util
import json
import os
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "skills/token-optimizer/scripts"))
import codemap_hint  # noqa: E402
import hook_runtime  # noqa: E402

DEAD = hook_runtime.DEAD_CLAIM_SECONDS


def _later(monkeypatch, seconds):
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + seconds)


def _released_with_claim(path):
    now = time.time() - 60
    path.write_text(json.dumps({"pid": 999999, "nonce": "a" * 32, "released": 1, "created_wall": now,
                                "reuse_wall": now, "expires_wall": now}))
    claim = path.with_name(f".{path.name}.reclaim-{hashlib.sha256(('owner:' + 'a' * 32).encode()).hexdigest()[:32]}")
    os.link(path, claim)
    return claim


def test_a_claim_left_by_a_dead_process_is_cleared(tmp_path, monkeypatch):
    lease = tmp_path / ".config.lease"
    _released_with_claim(lease)
    _later(monkeypatch, DEAD + 5)
    lock = hook_runtime.LeaseLock(lease, reclaim_released=True)
    assert lock.acquire() is True
    lock.release()
    assert sorted(p.name for p in tmp_path.iterdir()) == [".config.lease"]


def test_a_claim_in_use_is_left_alone(tmp_path):
    lease = tmp_path / ".config.lease"
    claim = _released_with_claim(lease)
    # The lock file itself is old; only the claim is new.
    os.utime(lease, (time.time() - 9 * DEAD,) * 2)
    if os.name == "nt":
        pytest.skip("Windows keeps no change time")
    assert hook_runtime.LeaseLock(lease, reclaim_released=True).acquire() is False
    assert claim.exists()


@pytest.mark.parametrize("which", ["codemap", "compile"])
def test_the_two_other_locks_recover_too(tmp_path, monkeypatch, which):
    lock = tmp_path / "building"
    lock.write_text("")
    st = os.stat(lock)
    mark = f"{st.st_dev}-{st.st_ino}-{st.st_mtime_ns}"
    if which == "codemap":
        take, claim = (lambda: codemap_hint._claim_building_lock(lock)), tmp_path / f".building.reclaim-{mark}"
        old = codemap_hint.LOCK_FRESH_S
    else:
        spec = importlib.util.spec_from_file_location("claim_runner", ROOT / "hooks/module_runner.py")
        runner = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(runner)
        take, claim = (lambda: runner._take_compile_lock(str(lock))), tmp_path / f"building.reclaim-{mark}"
        old = runner._COLD_COMPILE_LOCK_STALE_S
    os.link(lock, claim)
    _later(monkeypatch, max(old, DEAD) + 5)
    assert take() is True
    assert not claim.exists()
