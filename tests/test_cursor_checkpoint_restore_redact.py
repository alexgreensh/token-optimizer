"""Cursor restore reads redact the whole body before the 8 KB cut.

Checkpoint and restore-context files written by an older version (or before a
custom pattern) can hold a credential verbatim. Restore injected them as is,
and the byte cut could leave half a token that no pattern matches. Now the
body is redacted first, and with no redactor nothing is injected. A clean
checkpoint comes back byte for byte as before.

Secrets are assembled at runtime (push protection scans test files).
Run: python3 -m pytest tests/test_cursor_checkpoint_restore_redact.py -v
"""
from __future__ import annotations

import hashlib
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "skills" / "token-optimizer" / "scripts"))

import cursor_bridge_checkpoint as cbc  # noqa: E402

SECRET = "ghp_" + "R1t2Y3u4I5o6P7a8S9d0F1g2H3j4K5l6Z7x8"
FRAG = SECRET[4:16]
PREFIX = ("Token Optimizer checkpoint captured before compaction "
          "(restore after context rebuild):\n\n")
MARKER = "\n\n[truncated: checkpoint exceeds restore budget]"


def _ckpt(tmp_path: Path, body: str) -> Path:
    d = tmp_path / "token-optimizer" / "checkpoints"
    d.mkdir(parents=True, exist_ok=True)
    p = d / "c.md"
    p.write_text(body, encoding="utf-8")
    return p


def test_secret_straddling_the_byte_cut_is_redacted(tmp_path):
    budget = 8000 - len(PREFIX.encode()) - len(MARKER.encode())
    body = "a" * (budget - 10) + SECRET + "\n" + "b" * 4000
    out = cbc._read_checkpoint_bounded(str(_ckpt(tmp_path, body)), tmp_path)
    assert out is not None and SECRET[:8] not in out and FRAG not in out


def test_legacy_secret_in_checkpoint_body_is_redacted(tmp_path):
    out = cbc._read_checkpoint_bounded(str(_ckpt(tmp_path, f"# Checkpoint\nkey={SECRET}\n")), tmp_path)
    assert out is not None and FRAG not in out and "CREDENTIAL REDACTED" in out


@pytest.mark.parametrize("size", [200, 12000])
def test_clean_checkpoint_is_byte_identical(tmp_path, size):
    body = ("line of clean checkpoint text é\n" * (size // 32))[:size].strip()
    out = cbc._read_checkpoint_bounded(str(_ckpt(tmp_path, body)), tmp_path)
    budget = 8000 - len(PREFIX.encode())
    if len(body.encode()) > budget:
        body = body.encode()[: budget - len(MARKER.encode())].decode("utf-8", "ignore") + MARKER
    assert out == PREFIX + body


def test_no_redactor_means_no_restore(tmp_path, monkeypatch):
    import credential_patterns
    monkeypatch.setattr(credential_patterns, "redact_credentials",
                        lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("down")))
    assert cbc._read_checkpoint_bounded(str(_ckpt(tmp_path, "clean body")), tmp_path) is None


def _restore_file(tmp_path: Path, text: str):
    root = str(tmp_path / "project")
    to_dir = tmp_path / "to"
    folder = to_dir / "restore-context"
    folder.mkdir(parents=True)
    digest = hashlib.sha1(cbc.normalize_workspace(root).encode()).hexdigest()
    (folder / (digest + ".md")).write_text("<!-- source-end: %s -->\n%s" % (time.time(), text))
    return root, to_dir


def test_restore_context_is_redacted(tmp_path):
    root, to_dir = _restore_file(tmp_path, f"continuity token {SECRET}\n")
    out = cbc.restore_for_workspace({}, root, to_dir, None, lambda p: None, 60)
    assert out is not None and FRAG not in out


def test_clean_restore_context_is_byte_identical(tmp_path):
    text = "continuity: edited src/app.py, next run tests\n"
    root, to_dir = _restore_file(tmp_path, text)
    assert cbc.restore_for_workspace({}, root, to_dir, None, lambda p: None, 60) == text.strip()
