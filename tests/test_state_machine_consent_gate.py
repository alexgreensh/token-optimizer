"""State-machine tests for Enterprise Consent Gate & Bootstrap (consent-gate)."""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent


def _load_run_module():
    spec = importlib.util.spec_from_file_location("_to_run_sm_test", REPO / "hooks" / "run.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_reachability_all_named_states(tmp_path, monkeypatch):
    """Drive consent-gate through UNINITIALIZED -> BOOTSTRAP_RACE -> LEGACY_V5 -> CONSENTED -> OPTED_OUT -> CORRUPT -> HOST_DISABLED."""
    run = _load_run_module()
    home = tmp_path / "home"
    claude_dir = home / ".claude"
    cfg_dir = claude_dir / "token-optimizer"
    cfg_path = cfg_dir / "config.json"
    cfg_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    for k in ("CLAUDE_PLUGIN_DATA", "CODEX_HOME", "CLAUDE_CONFIG_DIR", "TOKEN_OPTIMIZER_RUNTIME",
              "TOKEN_OPTIMIZER_HOLDOUT", "TOKEN_OPTIMIZER_HOLDOUT_JOB"):
        monkeypatch.delenv(k, raising=False)

    # 1. UNINITIALIZED_NO_FILE -> fail-open True
    assert not cfg_path.exists()
    assert run._check_consent(REPO) is True

    # 2. BOOTSTRAP_RACE_WINDOW (config created without consent keys) -> fail-open True
    cfg_path.write_text(json.dumps({"last_hook_heal_check": 12345}), encoding="utf-8")
    assert run._check_consent(REPO) is True

    # 3. LEGACY_V5_WELCOME -> backfills enterprise_consent_shown: true atomically
    cfg_path.write_text(json.dumps({"v5_welcome_shown": True}), encoding="utf-8")
    assert run._check_consent(REPO) is True
    backfilled = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert backfilled.get("enterprise_consent_shown") is True

    # 4. CONSENTED -> True (idempotent replay)
    assert run._check_consent(REPO) is True
    assert run._check_consent(REPO) is True

    # 5. OPTED_OUT (enterprise_consent_shown: false) -> False even if v5_welcome_shown: true (I-CG1)
    cfg_path.write_text(json.dumps({"v5_welcome_shown": True, "enterprise_consent_shown": False}), encoding="utf-8")
    assert run._check_consent(REPO) is False
    # Verify opt-out was NOT overwritten by backfill
    after = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert after["enterprise_consent_shown"] is False

    # 6. CORRUPT_UNREADABLE -> fail-open True
    cfg_path.write_text("{corrupt json", encoding="utf-8")
    assert run._check_consent(REPO) is True

    # 7. SYMLINK refusal -> fail-open True, target untouched (I-CG4)
    real_target = tmp_path / "external.json"
    real_target.write_text(json.dumps({"enterprise_consent_shown": False}), encoding="utf-8")
    cfg_path.unlink()
    cfg_path.symlink_to(real_target)
    assert run._check_consent(REPO) is True

    # 8. HOST_DISABLED via settings.json enabledPlugins
    plugin_root = tmp_path / "plugin"
    (plugin_root / ".claude-plugin").mkdir(parents=True)
    (plugin_root / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": "token-optimizer"}), encoding="utf-8")
    (plugin_root / ".claude-plugin" / "marketplace.json").write_text(json.dumps({"name": "mkt"}), encoding="utf-8")
    (claude_dir / "settings.json").write_text(
        json.dumps({"enabledPlugins": {"token-optimizer@mkt": False}}), encoding="utf-8"
    )
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(plugin_root))
    assert run._plugin_disabled_by_host() is True


def test_holdout_sampling_suppresses_legacy_backfill(tmp_path, monkeypatch):
    """Invariant I-CG5: holdout sampling must not mutate config.json during legacy backfill."""
    run = _load_run_module()
    home = tmp_path / "home"
    cfg_path = home / ".claude" / "token-optimizer" / "config.json"
    cfg_path.parent.mkdir(parents=True)
    cfg_path.write_text(json.dumps({"v5_welcome_shown": True}), encoding="utf-8")

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    for k in ("CLAUDE_PLUGIN_DATA", "CODEX_HOME", "CLAUDE_CONFIG_DIR", "TOKEN_OPTIMIZER_RUNTIME"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("TOKEN_OPTIMIZER_HOLDOUT", "0.5")

    assert run._check_consent(REPO) is True
    assert "enterprise_consent_shown" not in json.loads(cfg_path.read_text(encoding="utf-8"))


def test_crash_during_backfill_replace_leaves_valid_config(tmp_path, monkeypatch):
    """Simulated crash at os.replace cleans up temp file and preserves prior config.json."""
    run = _load_run_module()
    home = tmp_path / "home"
    cfg_dir = home / ".claude" / "token-optimizer"
    cfg_path = cfg_dir / "config.json"
    cfg_dir.mkdir(parents=True)
    cfg_path.write_text(json.dumps({"v5_welcome_shown": True}), encoding="utf-8")

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    for k in ("CLAUDE_PLUGIN_DATA", "CODEX_HOME", "CLAUDE_CONFIG_DIR", "TOKEN_OPTIMIZER_RUNTIME",
              "TOKEN_OPTIMIZER_HOLDOUT", "TOKEN_OPTIMIZER_HOLDOUT_JOB"):
        monkeypatch.delenv(k, raising=False)

    def boom_replace(src, dst):
        raise OSError("simulated power cut")

    monkeypatch.setattr(os, "replace", boom_replace)
    assert run._check_consent(REPO) is True
    # No leftover .tmp files and original config still valid JSON
    assert list(cfg_dir.glob("*.tmp")) == []
    assert json.loads(cfg_path.read_text(encoding="utf-8")) == {"v5_welcome_shown": True}


def test_legacy_backfill_preserves_concurrent_opt_out(tmp_path, monkeypatch):
    run = _load_run_module()
    cfg_path = tmp_path / "token-optimizer" / "config.json"
    cfg_path.parent.mkdir()
    cfg_path.write_text('{"v5_welcome_shown": true}', encoding="utf-8")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    for key in ("CLAUDE_PLUGIN_DATA", "CODEX_HOME", "TOKEN_OPTIMIZER_RUNTIME",
                "TOKEN_OPTIMIZER_HOLDOUT", "TOKEN_OPTIMIZER_HOLDOUT_JOB"):
        monkeypatch.delenv(key, raising=False)
    load = json.load

    def concurrent_reset(file, *args, **kwargs):
        config = load(file, *args, **kwargs)
        if config == {"v5_welcome_shown": True}:
            replacement = cfg_path.with_suffix(".new")
            replacement.write_text(
                '{"v5_welcome_shown": true, "enterprise_consent_shown": false}',
                encoding="utf-8",
            )
            os.replace(replacement, cfg_path)
        return config

    monkeypatch.setattr(json, "load", concurrent_reset)
    assert run._check_consent(REPO) is False
    assert json.loads(cfg_path.read_text(encoding="utf-8"))["enterprise_consent_shown"] is False
