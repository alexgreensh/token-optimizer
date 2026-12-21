"""State-machine tests for Install Pointer, Plugin Data Identity & Locators (install-pointer)."""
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

import install_reconcile  # noqa: E402
import plugin_env  # noqa: E402
import runtime_env  # noqa: E402


def _write_plugin_json(root: Path, version: str) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "plugin.json").write_text(json.dumps({"name": "token-optimizer", "version": version}), encoding="utf-8")


def test_reachability_plugin_data_identity_and_orphan_reclaim(tmp_path, monkeypatch):
    """Drive REGISTERED_ACTIVE -> ORPHAN_DETECTED -> QUARANTINED -> RECLAIMED, plus foreign env rejection."""
    claude_home = tmp_path / ".claude"
    data_base = claude_home / "plugins" / "data"
    active_dir = data_base / "token-optimizer-main"
    orphan_dir = data_base / "token-optimizer-old"
    foreign_dir = data_base / "other-plugin-main"
    for d in (active_dir, orphan_dir, foreign_dir):
        d.mkdir(parents=True)

    manifest = claude_home / "plugins" / "installed_plugins.json"
    manifest.write_text(json.dumps({
        "plugins": {
            "token-optimizer@main": [{"installPath": str(tmp_path / "cache-main"), "version": "5.14.0"}]
        }
    }), encoding="utf-8")

    monkeypatch.setattr(plugin_env, "_RUNTIME_HOME", claude_home)
    monkeypatch.setattr(plugin_env, "_INSTALLED_PLUGINS", manifest)
    monkeypatch.setattr(plugin_env, "_PLUGIN_DATA_BASE", data_base)
    monkeypatch.setattr(plugin_env, "_LEGACY_BACKUP_DIR", claude_home / "_backups" / "token-optimizer")
    monkeypatch.delenv("TOKEN_OPTIMIZER_PLUGIN_DATA", raising=False)
    monkeypatch.delenv("CLAUDE_PLUGIN_DATA", raising=False)
    plugin_env.resolve_plugin_data_dir.cache_clear()

    # 1. REGISTERED_ACTIVE
    assert plugin_env.resolve_plugin_data_dir() == active_dir

    # 2. Foreign CLAUDE_PLUGIN_DATA rejected (I-IP2)
    monkeypatch.setenv("CLAUDE_PLUGIN_DATA", str(foreign_dir))
    assert plugin_env.resolve_claude_plugin_data_env() is None
    # Shared root itself rejected (I-IP1)
    monkeypatch.setenv("CLAUDE_PLUGIN_DATA", str(data_base))
    assert plugin_env.resolve_claude_plugin_data_env() is None
    monkeypatch.delenv("CLAUDE_PLUGIN_DATA", raising=False)

    # 3. ORPHAN_DETECTED (aged >= 10d, opt-in OFF -> NOT deleted, I-IP5)
    old_ts = time.time() - (15 * 86400)
    (orphan_dir / "old.txt").write_text("stale", encoding="utf-8")
    os.utime(orphan_dir / "old.txt", (old_ts, old_ts))
    os.utime(orphan_dir, (old_ts, old_ts))
    monkeypatch.delenv("TOKEN_OPTIMIZER_RECLAIM_ORPHANED_DATA", raising=False)
    assert plugin_env.reclaim_orphaned_plugin_data_dirs(min_age_days=7) == []
    assert orphan_dir.exists()

    # 4. Opt-in ON -> QUARANTINED -> RECLAIMED + audit log written
    monkeypatch.setenv("TOKEN_OPTIMIZER_RECLAIM_ORPHANED_DATA", "1")
    removed = plugin_env.reclaim_orphaned_plugin_data_dirs(min_age_days=7)
    assert removed == [orphan_dir]
    assert not orphan_dir.exists()
    assert active_dir.exists()
    assert (active_dir / "data" / "orphan-reclamation.log").is_file()

    # 5. Idempotent replay -> nothing left to reclaim
    assert plugin_env.reclaim_orphaned_plugin_data_dirs(min_age_days=7) == []


def test_reachability_install_reconcile_states(tmp_path, monkeypatch):
    """Drive install_reconcile through CANONICAL_NOOP -> CONFLICT_WARN -> RECONCILED + idempotent replay."""
    monkeypatch.setattr(install_reconcile, "detect_runtime", lambda: "claude")
    home = tmp_path / ".claude"
    dev_repo = tmp_path / "dev-repo"
    dev_skill = dev_repo / "skills" / "token-optimizer"
    dev_skill.mkdir(parents=True)
    _write_plugin_json(dev_repo, "5.14.0")

    # 1. CANONICAL_NOOP (no symlink, 0 caches)
    res0 = install_reconcile.detect_and_reconcile(claude_home_override=home)
    assert res0["action"] == "no-op"

    # Setup dev symlink + older cache skill
    (home / "skills").mkdir(parents=True, exist_ok=True)
    (home / "skills" / "token-optimizer").symlink_to(dev_skill)
    old_ver = home / "plugins" / "cache" / "mkt" / "token-optimizer" / "5.13.0"
    old_skill = old_ver / "skills" / "token-optimizer"
    old_skill.mkdir(parents=True)
    (old_skill / "SKILL.md").write_text("old", encoding="utf-8")
    _write_plugin_json(old_ver, "5.13.0")
    (home / "plugins" / "installed_plugins.json").write_text(json.dumps({
        "plugins": {"token-optimizer@mkt": [{"installPath": str(old_ver), "version": "5.13.0"}]}
    }), encoding="utf-8")

    # 2. RECONCILED: backup first, then remove stale cache skill (I-IP3)
    res1 = install_reconcile.detect_and_reconcile(claude_home_override=home)
    assert res1["action"] == "reconciled"
    assert not old_skill.exists()
    assert res1["backup"] and Path(res1["backup"]).is_dir()

    # Idempotent replay -> no-op
    res2 = install_reconcile.detect_and_reconcile(claude_home_override=home)
    assert res2["action"] == "no-op"

    # 3. CONFLICT_WARN when cache is newer than symlink
    new_ver = home / "plugins" / "cache" / "mkt" / "token-optimizer" / "5.15.0"
    new_skill = new_ver / "skills" / "token-optimizer"
    new_skill.mkdir(parents=True)
    _write_plugin_json(new_ver, "5.15.0")
    res3 = install_reconcile.detect_and_reconcile(claude_home_override=home)
    assert res3["action"] == "warn"
    assert new_skill.exists()


def test_reconcile_uninstall_protects_live_daemon(tmp_path, monkeypatch):
    """Invariant I-IP4: live daemon disproves stale manifest entry unless daemon_already_stopped=True."""
    home = tmp_path / ".claude"
    (home / "plugins").mkdir(parents=True)
    manifest = home / "plugins" / "installed_plugins.json"
    manifest.write_text(json.dumps({
        "plugins": {
            "token-optimizer@mkt": [{"installPath": str(tmp_path / "gone"), "version": "5.14.0"}],
            "other-plugin@mkt": [{"installPath": str(tmp_path / "other"), "version": "1.0.0"}],
        }
    }), encoding="utf-8")

    monkeypatch.setattr(install_reconcile, "_dashboard_daemon_alive", lambda *a, **kw: True)
    kept = install_reconcile.reconcile_uninstall(home, remove=True, daemon_already_stopped=False)
    assert kept["removed"] == []
    assert "token-optimizer@mkt" in json.loads(manifest.read_text(encoding="utf-8"))["plugins"]

    pruned = install_reconcile.reconcile_uninstall(home, remove=True, daemon_already_stopped=True)
    assert len(pruned["removed"]) == 1
    after = json.loads(manifest.read_text(encoding="utf-8"))["plugins"]
    assert "token-optimizer@mkt" not in after
    assert "other-plugin@mkt" in after


@pytest.mark.xfail(
    strict=True,
    reason="DEFECT D11: runtime_env._store_ancestor_negative uses a shared per-PID temp filename without O_EXCL or lock, causing concurrent threads to collide and drop entries",
)
def test_defect_d11_ancestor_cache_concurrent_threads_temp_collision(tmp_path, monkeypatch):
    """Invariant I-IP7: concurrent writers to ancestor-scan-v2.json must not collide on temp file or lose entries."""
    cache_path = tmp_path / "ancestor-scan-v2.json"
    monkeypatch.setattr(runtime_env, "_ancestor_cache_path", lambda: cache_path)
    keys = iter(["k-writer-1", "k-writer-2"])
    # Simulate two distinct keys writing concurrently in the same process
    tmp_expected = cache_path.with_name(f".{cache_path.name}.{os.getpid()}.tmp")
    seen_tmps = []
    real_replace = os.replace

    def spy_replace(src, dst):
        seen_tmps.append(str(src))
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", spy_replace)
    monkeypatch.setattr(runtime_env, "_ancestor_cache_key", lambda: next(keys))
    runtime_env._store_ancestor_negative()
    runtime_env._store_ancestor_negative()
    # Two writes must use distinct unique temp filenames (not the same per-PID path)
    assert len(set(seen_tmps)) == 2 and str(tmp_expected) not in seen_tmps
