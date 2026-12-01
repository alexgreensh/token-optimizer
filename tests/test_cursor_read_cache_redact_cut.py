"""Cursor read cache: redact before the cut, and never persist a raw path key.

* The structure map was cut to 2,000 chars BEFORE redaction, so a secret
  straddling the cut lost its shape and was served half-raw.
* The fingerprint store keyed entries by the raw file path, so a path that
  embeds a credential reached disk. Keys are now a sha256 of the path, and an
  older raw-path key is dropped on load (a miss means a normal full read).

Secrets are assembled at runtime (push protection scans test files).
Run: python3 -m pytest tests/test_cursor_read_cache_redact_cut.py -v
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "skills" / "token-optimizer" / "scripts"))

import cursor_read_cache as rc  # noqa: E402
import read_cache  # noqa: E402
import structure_map  # noqa: E402

SECRET = "ghp_" + "M1n2B3v4C5x6Z7l8K9j0H1g2F3d4S5a6P7o8"
FRAG = SECRET[4:16]


def _summary(text: str):
    return structure_map.StructureMapResult(
        file_path="a.py", language="python", replacement_type="structure", replacement_text=text,
        replacement_tokens_est=1, confidence=1.0, fingerprint="f", eligible=True, reason="",
        generated_like=False, parse_ok=True, line_count=1)


def test_secret_straddling_the_cut_is_redacted(monkeypatch, tmp_path):
    text = "x" * 1990 + SECRET + "\n" + "def f(): pass\n" * 50
    monkeypatch.setattr(structure_map, "summarize_code_file", lambda _p: _summary(text))
    msg = rc._structure_message(str(tmp_path / "a.py"))
    assert msg is not None
    assert SECRET[:8] not in msg and FRAG not in msg, msg[1980:2100]


def test_clean_map_message_is_byte_identical(monkeypatch, tmp_path):
    for text in ("def f(): pass\n" * 10, "def g(): pass\n" * 900):
        monkeypatch.setattr(structure_map, "summarize_code_file", lambda _p, t=text: _summary(t))
        cut = text if len(text) <= 2000 else text[:2000] + "\n[truncated: structure map exceeds budget]"
        expected = read_cache._build_structure_message(
            str(tmp_path / "a.py"), _summary(cut), max(1, len(cut) // 4))
        assert rc._structure_message(str(tmp_path / "a.py")) == expected


def test_no_redactor_means_no_map(monkeypatch, tmp_path):
    import credential_patterns
    monkeypatch.setattr(credential_patterns, "redact_credentials",
                        lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("down")))
    monkeypatch.setattr(structure_map, "summarize_code_file", lambda _p: _summary("def f(): pass\n"))
    assert rc._structure_message(str(tmp_path / "a.py")) is None


@pytest.fixture()
def cur(monkeypatch, tmp_path):
    c = tmp_path / ".cursor"
    c.mkdir()
    monkeypatch.setattr(rc, "_home", lambda: c)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(rc.os.path, "expanduser", lambda p: str(tmp_path) if p == "~" else p)
    return c


def test_store_never_holds_the_raw_path(cur, tmp_path):
    d = tmp_path / SECRET
    d.mkdir()
    target = d / "mod.py"
    target.write_text("def f():\n    return 1\n", encoding="utf-8")
    rc.evaluate({"tool_name": "Read", "agent_id": "parent", "tool_args": {"file_path": str(target)},
                 "conversation_id": "conv-k", "tool_use_id": "t1", "workspace_roots": [str(d)]})
    raw = rc._store_path("conv-k").read_text(encoding="utf-8")
    assert json.loads(raw)["files"], raw
    assert FRAG not in raw


def test_legacy_raw_path_key_is_dropped_on_load(cur):
    agent = "a" * 64
    rc._save_store("conv-l", {"files": {
        f"{agent}:/legacy/{SECRET}/mod.py": {"ts": 1, "hash": "h"},
        f"{agent}:" + rc._file_key("/legacy/mod.py"): {"ts": 2, "hash": "h"},
    }})
    files = rc._load_store("conv-l")["files"]
    assert list(files) == [f"{agent}:" + rc._file_key("/legacy/mod.py")]
