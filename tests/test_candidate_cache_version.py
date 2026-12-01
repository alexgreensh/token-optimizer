"""A cached example written before the redact-first cuts is never served.

Run: python3 -m pytest tests/test_candidate_cache_version.py -v
"""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "token-optimizer" / "scripts"))
import deterministic_candidates as dc  # noqa: E402

SECRET = "Tr0ub4dor3xyz"


def _price(*_a, **_k):
    return 0.0


def _serve(tmp_path, monkeypatch, version):
    log = tmp_path / "s.jsonl"
    log.write_text("{}\n", encoding="utf-8")
    files = [(log, log.stat().st_mtime)]
    with monkeypatch.context() as patch:
        patch.setattr(dc, "ALGO_VERSION", version)
        key = dc.cache_key("claude", 30, 60, "", files)
    assert dc.cache_store(tmp_path / "cache", key, {"status": "ok", "candidates": [{"example": "login " + SECRET}]})
    return dc.run("claude", files, _price, cache_dir=tmp_path / "cache", max_sessions=60, use_cache=True, budget_s=30.0)


@pytest.mark.parametrize("version", [4, 5])
def test_an_older_entry_is_not_served(tmp_path, monkeypatch, version):
    res = _serve(tmp_path, monkeypatch, version)
    assert not res.get("cached") and SECRET not in json.dumps(res)


def test_the_current_version_is_served(tmp_path, monkeypatch):
    assert _serve(tmp_path, monkeypatch, dc.ALGO_VERSION).get("cached") is True
