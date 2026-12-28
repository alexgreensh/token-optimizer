"""State-machine tests for Cold-Compile Bytecode Gate (cold-compile-gate)."""
from __future__ import annotations

import importlib.util
import os
import py_compile
import sys
import time
from pathlib import Path

import pytest

HOOKS_DIR = Path(__file__).resolve().parent.parent / "hooks"
SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "skills" / "token-optimizer" / "scripts"
for _p in (str(HOOKS_DIR), str(SCRIPTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import module_runner  # noqa: E402


def _make_mini_scripts(tmp_path: Path, body: str = "X = 1\n") -> Path:
    scripts = tmp_path / "scripts"
    scripts.mkdir(parents=True, exist_ok=True)
    (scripts / "measure.py").write_text(body, encoding="utf-8")
    return scripts


def test_reachability_all_named_states(tmp_path, monkeypatch):
    """Exercise COLD -> COMPILING -> WARM -> FAILED_FOR_SOURCE -> LOCK_STALE -> DEGRADED_INLINE."""
    scripts = _make_mini_scripts(tmp_path)
    measure_src = str(scripts / "measure.py")
    monkeypatch.setattr(sys, "pycache_prefix", str(tmp_path / "pycache"))

    cache = module_runner._bytecode_path(measure_src)
    cache_dir = Path(cache).parent
    lock = cache_dir / module_runner._COLD_COMPILE_LOCK
    failed = cache_dir / module_runner._COLD_COMPILE_FAILED

    # 1. COLD
    assert module_runner._bytecode_fresh(measure_src, cache) is False

    # 2. COMPILING -> wait expires -> returns False (silent exit 0)
    cache_dir.mkdir(parents=True, exist_ok=True)
    assert module_runner._take_compile_lock(str(lock)) is True
    assert lock.exists()
    # Another hook sees COMPILING and returns False after wait_s=0
    assert module_runner._measure_bytecode_ready(str(scripts), wait_s=0.0) is False

    # 3. WARM
    py_compile.compile(measure_src, cfile=cache, doraise=True,
                       invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP)
    assert module_runner._bytecode_fresh(measure_src, cache) is True
    assert module_runner._measure_bytecode_ready(str(scripts), wait_s=0.0) is True

    # 4. Source changes -> back to COLD
    (scripts / "measure.py").write_text("X = 2222\n", encoding="utf-8")
    assert module_runner._bytecode_fresh(measure_src, cache) is False

    # 5. FAILED_FOR_SOURCE -> falls back to inline compile (returns True)
    failed.write_text(module_runner._source_set_key(measure_src), encoding="utf-8")
    assert module_runner._compile_failed_for(str(failed), measure_src) is True
    assert module_runner._measure_bytecode_ready(str(scripts), wait_s=0.0) is True

    # Source changes again -> stale .failed is ignored
    (scripts / "measure.py").write_text("X = 333333\n", encoding="utf-8")
    assert module_runner._compile_failed_for(str(failed), measure_src) is False

    # 6. LOCK_STALE -> reclaimed
    old_t = time.time() - (module_runner._COLD_COMPILE_LOCK_STALE_S + 10.0)
    os.utime(lock, (old_t, old_t))
    assert module_runner._take_compile_lock(str(lock)) is True

    # 7. DEGRADED_INLINE when spawn fails -> real _start_background_compile unlinks lock and returns True
    lock.unlink(missing_ok=True)
    import spawn_utils
    monkeypatch.setattr(spawn_utils, "spawn_detached", lambda *a, **kw: None)
    assert module_runner._measure_bytecode_ready(str(scripts), wait_s=0.0) is True
    assert not lock.exists()


def test_idempotent_warm_check_and_negative_env_override(tmp_path, monkeypatch):
    """Repeated warm checks stay True; negative TOKEN_OPTIMIZER_COLD_COMPILE_WAIT_S disables gate."""
    scripts = _make_mini_scripts(tmp_path)
    measure_src = str(scripts / "measure.py")
    monkeypatch.setattr(sys, "pycache_prefix", str(tmp_path / "pycache"))
    cache = module_runner._bytecode_path(measure_src)
    Path(cache).parent.mkdir(parents=True, exist_ok=True)
    py_compile.compile(measure_src, cfile=cache, doraise=True,
                       invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP)

    assert module_runner._measure_bytecode_ready(str(scripts), wait_s=0.0) is True
    assert module_runner._measure_bytecode_ready(str(scripts), wait_s=0.0) is True

    monkeypatch.setenv(module_runner._COLD_COMPILE_WAIT_ENV, "-1")
    assert module_runner._cold_compile_wait("userpromptsubmit_runner") is None


def test_crash_truncated_failed_marker_is_fail_open(tmp_path, monkeypatch):
    """A crash leaving a truncated .failed marker does not block recompilation."""
    scripts = _make_mini_scripts(tmp_path)
    measure_src = str(scripts / "measure.py")
    failed = tmp_path / module_runner._COLD_COMPILE_FAILED
    failed.write_text("partial-truncated", encoding="utf-8")
    assert module_runner._compile_failed_for(str(failed), measure_src) is False


def test_defect_d9_concurrent_stale_lock_takeover_single_winner(tmp_path, monkeypatch):
    """Invariant I-CCG3: two contenders taking over the same stale lock must yield at most 1 winner."""
    lock = tmp_path / module_runner._COLD_COMPILE_LOCK
    lock.write_text("99999 0.0\n", encoding="utf-8")
    stale_t = time.time() - (module_runner._COLD_COMPILE_LOCK_STALE_S + 30.0)
    os.utime(lock, (stale_t, stale_t))

    real_unlink = os.unlink
    interleaved = {"done": False}
    winner_a = {"got": False}

    def racer_unlink(path):
        if str(path) == str(lock) and not interleaved["done"]:
            interleaved["done"] = True
            # Racer A completes takeover and installs its FRESH lock right before Racer B unlinks!
            real_unlink(path)
            winner_a["got"] = module_runner._take_compile_lock(str(lock))
            assert winner_a["got"] is True
            # Now Racer B executes its blind os.unlink(lock) on Racer A's fresh lock
        return real_unlink(path)

    monkeypatch.setattr(os, "unlink", racer_unlink)
    winner_b = module_runner._take_compile_lock(str(lock))
    # Both Racer A and Racer B must NOT win simultaneously!
    assert (int(winner_a["got"]) + int(bool(winner_b))) == 1


def test_d9_rename_interleaving_restores_winner_fresh_lock(tmp_path, monkeypatch):
    """Non-vacuous check on the new hardlink-pin + rename path: if Racer A replaces the stale lock right before Racer B renames, Racer B restores A's fresh lock and returns False."""
    lock = tmp_path / module_runner._COLD_COMPILE_LOCK
    lock.write_text("99999 0.0\n", encoding="utf-8")
    stale_t = time.time() - (module_runner._COLD_COMPILE_LOCK_STALE_S + 30.0)
    os.utime(lock, (stale_t, stale_t))

    real_rename = os.rename
    interleaved = {"done": False, "a_ino": None}

    def racer_rename(src, dst):
        if str(src) == str(lock) and not interleaved["done"]:
            interleaved["done"] = True
            # Racer A removes stale lock and installs a brand-new fresh lock before Racer B renames!
            os.unlink(lock)
            fd = os.open(str(lock), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            os.write(fd, b"12345 9999999999.0\n")
            os.close(fd)
            interleaved["a_ino"] = os.stat(lock).st_ino
        return real_rename(src, dst)

    monkeypatch.setattr(os, "rename", racer_rename)
    assert module_runner._take_compile_lock(str(lock)) is False
    assert interleaved["done"] is True
    # Racer A's fresh lock must still be intact at `lock` with the exact same inode!
    assert lock.exists() and os.stat(lock).st_ino == interleaved["a_ino"]
