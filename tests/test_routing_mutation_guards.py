"""Exercise interacting routing writers, including the pre-version writer."""
from contextlib import contextmanager
from pathlib import Path
import os
import re

import pytest


@pytest.fixture
def routing(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "skills/token-optimizer/scripts"))
    import injection
    path = tmp_path / "CLAUDE.md"

    def write(version, advice, **kwargs):
        return injection.inject_managed_block(path, "MODEL_ROUTING", advice,
                                              writer_version=version, **kwargs)

    return path, write


def test_pre_version_writer_cannot_replace_current_advice(routing):
    # d135c79e injection.py matches the first complete legacy pair or appends.
    path, write = routing
    path.write_text("user notes\n")
    write("5.14.0", "newest")
    opening = "<!-- TOKEN_OPTIMIZER:MODEL_ROUTING -->"
    closing = "<!-- /TOKEN_OPTIMIZER:MODEL_ROUTING -->"
    old = opening + "\nobsolete\n<!-- updated 2000-01-01T00:00 -->\n" + closing
    pattern = re.compile(re.escape(opening) + ".*?" + re.escape(closing), re.DOTALL)
    before = path.read_text()
    for _ in range(2):
        text = path.read_text()
        match = pattern.search(text)
        path.write_text(text[:match.start()] + old + text[match.end():] if match
                        else text.rstrip("\n") + "\n\n" + old + "\n")
        assert "newest" in path.read_text() and "v5.14.0" in path.read_text()
    write("5.14.0", "newest")
    assert path.read_text() == before


def test_stale_removal_respects_version(routing):
    import injection
    path, write = routing
    write("5.14.0", "newest", timestamp="2000-01-01T00:00")
    before = path.read_bytes()
    result = injection.remove_managed_block(path, "MODEL_ROUTING", stale_only=True,
                                            writer_version="5.13.99")
    assert result["action"] != "removed"
    assert path.read_bytes() == before


@pytest.mark.parametrize("legacy", [False, True])
def test_identical_advice_advances_version_without_changing_prompt(routing, legacy):
    path, write = routing
    write("0.0.0" if legacy else "5.13.9", "same")
    before = path.read_bytes()
    assert write("5.13.100", "same")["action"] == "unchanged"
    assert write("5.13.99", "downgrade")["action"] == "unchanged"
    assert path.read_bytes() == before


@pytest.mark.parametrize("remove", [True, False])
def test_instruction_symlink_is_never_followed(routing, remove):
    import injection
    path, write = routing
    write("5.13.9", "original")
    notes = path.rename(path.with_name("notes.md"))
    original = notes.read_bytes()
    path.symlink_to(notes)
    with pytest.raises((ValueError, OSError)):
        if remove:
            injection.remove_managed_block(path, "MODEL_ROUTING")
        else:
            write("5.14.0", "replacement")
    assert path.is_symlink()
    assert notes.read_bytes() == original


def test_stale_removal_rechecks_inside_lease(routing, monkeypatch):
    import injection
    import hook_runtime
    path, write = routing
    write("5.13.9", "old", timestamp="2000-01-01T00:00")
    stale = path.read_bytes()
    assert injection.check_staleness(path, "MODEL_ROUTING")["stale"]
    write("5.14.0", "fresh")
    fresh = path.read_bytes()
    path.write_bytes(stale)

    @contextmanager
    def refresh(*args, **kwargs):
        assert kwargs["acquire_timeout"] == 0
        path.write_bytes(fresh)
        yield True

    monkeypatch.setattr(hook_runtime, "lease_lock", refresh)
    result = injection.remove_managed_block(path, "MODEL_ROUTING", stale_only=True,
                                            writer_version="5.14.0")
    assert result["action"] != "removed"
    assert path.read_bytes() == fresh


def test_changed_routing_does_not_fsync(routing, monkeypatch):
    _, write = routing
    monkeypatch.setattr(os, "fsync", lambda *a: pytest.fail("hook must not fsync"))
    assert write("5.13.9", "first")["action"] == "inserted"
    assert write("5.14.0", "second")["action"] == "replaced"


def test_stale_cleanup_leaves_version_floor_and_user_text(routing):
    import injection
    path, write = routing
    notes = b"one\r\n\r\n\r\ntwo\r\n"
    path.write_bytes(notes)
    write("5.13.9", "old", timestamp="2000-01-01T00:00")
    write("5.13.100", "old")
    injection.expire_stale([path], "MODEL_ROUTING", "5.13.99")
    assert b"old" in path.read_bytes()
    injection.expire_stale([path], "MODEL_ROUTING", "5.13.100")
    assert path.read_bytes() == notes
    assert write("5.13.99", "downgrade")["action"] == "unchanged"
    assert path.read_bytes() == notes
    assert write("5.13.100", "new")["action"] == "inserted"


def test_version_only_race_rechecks_sidecar_after_lease(routing, monkeypatch):
    import hook_runtime
    path, write = routing
    write("5.13.9", "same")
    first = path.read_bytes()
    lease = hook_runtime.lease_lock

    @contextmanager
    def another_writer(*args, **kwargs):
        monkeypatch.setattr(hook_runtime, "lease_lock", lease)
        assert write("5.13.100", "same")["action"] == "unchanged"
        yield True

    monkeypatch.setattr(hook_runtime, "lease_lock", another_writer)
    assert write("5.13.99", "downgrade")["action"] == "unchanged"
    assert path.read_bytes() == first


def test_symlink_swap_after_staging_rejects_target_even_with_identical_bytes(routing, monkeypatch):
    path, write = routing
    write("5.13.9", "old")
    original = path.read_bytes()
    notes = path.with_name("notes.md")
    chmod = os.chmod

    def swap(staged, *args, **kwargs):
        if Path(staged).name.startswith(".CLAUDE.md."):
            path.rename(notes)
            path.symlink_to(notes)
        chmod(staged, *args, **kwargs)

    monkeypatch.setattr(os, "chmod", swap)
    with pytest.raises((OSError, ValueError)):
        write("5.14.0", "new")
    assert path.is_symlink() and notes.read_bytes() == original
