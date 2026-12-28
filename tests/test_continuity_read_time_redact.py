"""Checkpoint restore and cold-resume redact recovered text BEFORE any cut.

Write-time redaction covers new checkpoints only. A checkpoint, sidecar,
session_log field or intel summary written by an older version can hold a
credential verbatim; restore cut it (4,000 / 200 / 120 / 8 chars) and injected
it, and a cut secret no longer matches its pattern. Now the whole text is
redacted first (bounded with a margin), and no redactor means no text. A clean
checkpoint comes back byte for byte as before.

Secrets are assembled at runtime (push protection scans test files).
Run: python3 -m pytest tests/test_continuity_read_time_redact.py -v
"""
from __future__ import annotations

import sqlite3
import time

import pytest

from test_checkpoint_task_state import SID, _restore, _write_cp, m  # noqa: F401

SECRET = "ghp_" + "T1y2U3i4O5p6A7s8D9f0G1h2J3k4L5z6X7c8"
FRAG = SECRET[4:16]


def _down(monkeypatch):
    import credential_patterns
    monkeypatch.setattr(credential_patterns, "redact_credentials",
                        lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("down")))


def test_body_secret_straddling_the_cut_is_redacted(m):
    mod, cp_dir, _ = m
    _write_cp(cp_dir, SID, "20261004-100000", "stop",
              "## Active Task\n" + "w" * 3975 + SECRET + "\nmore\n")
    out = _restore(mod, SID)
    assert "[RECOVERED DATA" in out and FRAG not in out and SECRET[:8] not in out


def test_clean_body_is_unchanged_by_redaction(m, monkeypatch):
    mod, cp_dir, _ = m
    body = "## Active Task\nship the parser\n## Next Action\nrun tests\n" + "line\n" * 2000
    _write_cp(cp_dir, SID, "20261004-100000", "stop", body)
    real = _restore(mod, SID)
    import credential_patterns
    monkeypatch.setattr(credential_patterns, "redact_credentials", lambda t, **_k: t)
    assert real == _restore(mod, SID) and "run tests" in real


def test_scalar_secret_straddling_the_cut_is_redacted(m):
    mod, _, _ = m
    out = mod._safe_recovered_scalar("task " + "w" * 180 + SECRET, 200)
    assert FRAG[:4] not in out and SECRET[:6] not in out


def test_clean_scalar_is_unchanged(m):
    mod, _, _ = m
    assert mod._safe_recovered_scalar("  fix\tthe   parser \n now ", 12) == "fix the pars"


def test_no_redactor_means_no_text(m, monkeypatch):
    mod, _, _ = m
    _down(monkeypatch)
    assert mod._neutralize_recovered_body("clean body", limit=100) == ""
    assert mod._safe_recovered_scalar("clean", 100) == ""


def test_cold_resume_session_label_is_redacted(m, monkeypatch):
    mod, _, _ = m
    monkeypatch.setattr(mod, "_best_checkpoint_for_session", lambda *_a, **_k: None)
    monkeypatch.setattr(mod, "_session_log_row", lambda *_a, **_k: {
        "topic": "deploy with " + SECRET, "project": "-demo-app", "date": "2026-01-02"})
    out = mod.build_lean_resume_context(SECRET)
    assert out and SECRET[:8] not in out and FRAG not in out


def test_cold_resume_clean_session_label_is_unchanged(m, monkeypatch):
    mod, _, _ = m
    monkeypatch.setattr(mod, "_best_checkpoint_for_session", lambda *_a, **_k: None)
    monkeypatch.setattr(mod, "_session_log_row", lambda *_a, **_k: {
        "topic": "ship it", "project": "-demo-app", "date": "2026-01-02"})
    assert f"(session {SID[:8]}, 2026-01-02):" in mod.build_lean_resume_context(SID)


def _plant_intel(mod, summary):
    from session_store import SessionStore
    store = SessionStore(SID)
    try:
        conn = store._connect()
        conn.execute("INSERT INTO context_intel_events (tool_name, tool_use_id, summary, output_chars,"
                     " timestamp) VALUES (?,?,?,?,?)", ("Bash", "t1", summary, 10, time.time()))
        conn.commit()
    finally:
        store.close()


def test_intel_digest_summary_is_redacted(m, monkeypatch):
    """The optional digest is still redacted on read."""
    monkeypatch.setenv("TOKEN_OPTIMIZER_RESTORE_DIGEST", "1")
    mod, cp_dir, _ = m
    _write_cp(cp_dir, SID, "20261004-100000", "stop", "## Active Task\nship it\n")
    _plant_intel(mod, "x" * 100 + SECRET + " tail")
    out = _restore(mod, SID)
    assert "Prior tool outputs" in out and FRAG not in out and SECRET[:8] not in out


def test_intel_digest_clean_summary_is_unchanged(m, monkeypatch):
    monkeypatch.delenv("TOKEN_OPTIMIZER_RESTORE_DIGEST", raising=False)
    mod, cp_dir, _ = m
    _write_cp(cp_dir, SID, "20261004-100000", "stop", "## Active Task\nship it\n")
    _plant_intel(mod, "ran 12 tests, 12 passed\nsecond line")
    default = _restore(mod, SID)
    assert "ship it" in default and "Prior tool outputs" not in default and "ran 12" not in default
    monkeypatch.setenv("TOKEN_OPTIMIZER_RESTORE_DIGEST", "1")
    assert "  - ran 12 tests, 12 passed\n" in _restore(mod, SID)
