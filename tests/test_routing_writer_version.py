"""Routing writes must be monotonic and keep unchanged prompt bytes cached."""
from pathlib import Path
from types import SimpleNamespace
import sys

import pytest


@pytest.fixture
def writer(tmp_path, monkeypatch):
    scripts = Path(__file__).resolve().parents[1] / "skills/token-optimizer/scripts"
    monkeypatch.syspath_prepend(str(scripts))
    import injection
    file = tmp_path / "CLAUDE.md"
    file.write_bytes(b"personal notes\r\n")

    def write(version, body, **kwargs):
        monkeypatch.setitem(sys.modules, "measure", SimpleNamespace(TOKEN_OPTIMIZER_VERSION=version))
        return injection.inject_managed_block(file, "MODEL_ROUTING", body, **kwargs)

    return file, write


def test_newer_block_survives_old_writer_and_dry_run(writer):
    file, write = writer
    assert write("5.13.9", "old")["action"] == "inserted"
    assert write("5.13.100", "new")["action"] == "replaced"
    new = file.read_bytes()
    assert b"5.13.100" in new
    assert new.startswith(b"personal notes\r\n")
    for version in ("5.13.99", "4.99.999", "0.0.0"):
        for dry in (True, False):
            result = write(version, "old", dry_run=dry)
            assert result["action"] == "unchanged"
            assert result["diff"] == ""
            assert file.read_bytes() == new


def test_identical_routing_never_touches_file(writer, monkeypatch):
    file, write = writer
    import injection
    write("5.13.9", "same", timestamp="2026-01-01T00:00")
    saved = file.stat()
    monkeypatch.setattr(injection, "_write_atomic", lambda *a, **k: pytest.fail("redundant write"))
    assert write("5.13.100", "same", timestamp="2026-12-20T00:00")["action"] == "unchanged"
    assert file.stat().st_mtime_ns == saved.st_mtime_ns
    assert file.stat().st_ino == saved.st_ino


def test_preserve_legacy_until_content_changes(writer):
    file, write = writer
    legacy = (b"<!-- TOKEN_OPTIMIZER:MODEL_ROUTING -->\nsame\n"
              b"<!-- updated 2026-01-01T00:00 -->\n<!-- /TOKEN_OPTIMIZER:MODEL_ROUTING -->\n")
    file.write_bytes(legacy)
    assert write("5.13.9", "same")["action"] == "unchanged"
    assert file.read_bytes() == legacy
    assert write("5.13.10", "new")["action"] == "replaced"
    assert b"5.13.10" in file.read_bytes()
    assert b"2026-01-01" not in file.read_bytes()


def test_recheck_newer_version_after_lease_acquisition(writer, monkeypatch):
    from contextlib import contextmanager
    import hook_runtime

    file, write = writer
    write("5.14.0", "newest")
    winner = file.read_bytes()
    file.write_bytes(b"notes\n")

    @contextmanager
    def newer_won(*args, **kwargs):
        assert kwargs["acquire_timeout"] == 0
        file.write_bytes(winner)
        yield True

    monkeypatch.setattr(hook_runtime, "lease_lock", newer_won)
    assert write("5.13.99", "old")["action"] == "unchanged"
    assert file.read_bytes() == winner


def test_changed_advice_gets_fresh_stamp_without_growing_prompt(writer, monkeypatch):
    file, write = writer
    import injection
    from token_estimate import estimate_tokens
    body = ("## Model & Effort Routing (by Token Optimizer)\n"
            'Pick a model.\n- For a specific task, run: `measure.py route --task "..."`.')
    write("5.13.88", body, timestamp="2026-01-01T00:00")
    text = file.read_text()
    assert "updated 2026-01-01T00:00 v5.13.88" in text
    assert len(text.split(" -->\n", 1)[1].split("\n<!-- updated", 1)[0]) + len(" v5.13.88") < len(body)
    old = ("personal notes\n\n<!-- TOKEN_OPTIMIZER:MODEL_ROUTING -->\n" + body
           + "\n<!-- updated 2026-01-01T00:00 -->\n<!-- /TOKEN_OPTIMIZER:MODEL_ROUTING -->\n")
    assert estimate_tokens(text) < estimate_tokens(old)
    monkeypatch.setattr(injection, "_write_atomic", lambda *a, **k: pytest.fail("cache invalidated"))
    assert write("5.13.89", body)["action"] == "unchanged"
