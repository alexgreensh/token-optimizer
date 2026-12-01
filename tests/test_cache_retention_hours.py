"""TOKEN_OPTIMIZER_CACHE_RETENTION_HOURS: default 48, clamped to 1..720, invalid means 48."""
import os
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "skills/token-optimizer/scripts"))
import session_store  # noqa: E402
import session_store_guard  # noqa: E402

ENV = "TOKEN_OPTIMIZER_CACHE_RETENTION_HOURS"


@pytest.mark.parametrize("raw,hours", [
    (None, 48), ("", 48), ("  ", 48), ("48", 48), (" 72 ", 72), ("1", 1), ("720", 720),
    ("0", 1), ("-5", 1), ("721", 720), ("9999", 720), ("+24", 24),
    ("bad", 48), ("48.5", 48), ("1e3", 48), ("1_0", 48), ("inf", 48), ("nan", 48),
    ("\u0663\u0660", 48), ("24h", 48), ("9" * 5000, 48),
])
def test_clamping(monkeypatch, raw, hours):
    monkeypatch.delenv(ENV, raising=False)
    if raw is not None:
        monkeypatch.setenv(ENV, raw)
    assert session_store_guard.retention_hours() == hours


@pytest.mark.skipif(session_store_guard.fcntl is None, reason="stores are never pruned without file locks")
@pytest.mark.parametrize("raw,age,kept", [
    (None, 47, True), (None, 49, False), ("72", 49, True), ("72", 73, False),
    ("9999", 719, True), ("9999", 721, False), ("bad", 49, False), ("0", 2, False),
])
def test_cleanup_uses_the_setting(tmp_path, monkeypatch, raw, age, kept):
    monkeypatch.delenv(ENV, raising=False)
    if raw is not None:
        monkeypatch.setenv(ENV, raw)
    monkeypatch.setattr(session_store, "SESSION_STORE_DIR", tmp_path)
    db = tmp_path / "s.db"
    db.write_bytes(b"x")
    stamp = time.time() - age * 3600
    os.utime(db, (stamp, stamp))
    assert session_store.cleanup_old_stores() == (0 if kept else 1)
    assert db.exists() is kept
