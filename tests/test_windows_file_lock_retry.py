"""A file another program holds for a moment must not cost the saved state."""
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "token-optimizer" / "scripts"))
import carry_result_shrink  # noqa: E402
import hook_context  # noqa: E402


@pytest.fixture
def locked(monkeypatch):
    """The next N replaces fail the way Windows does while a file is open."""
    left, real = [0], os.replace

    def held(src, dst):
        if left[0]:
            left[0] -= 1
            raise PermissionError(13, "sharing violation")
        real(src, dst)

    class WindowsOs:
        name, replace = "nt", staticmethod(held)

        def __getattr__(self, key):
            return getattr(os, key)

    monkeypatch.setattr(hook_context, "os", WindowsOs())
    return left


def test_a_short_lock_does_not_lose_the_lines_already_shown(locked, monkeypatch, tmp_path):
    monkeypatch.setattr(carry_result_shrink, "_index_path", lambda store_id: tmp_path / "index.json")
    locked[0] = 2
    carry_result_shrink._save_index("invented", {"ctx": ["a"]})
    assert hook_context.read_json_dict(tmp_path / "index.json")["ctx"] == ["a"]


def test_a_lasting_lock_gives_up_and_leaves_nothing_behind(locked, tmp_path):
    (tmp_path / "state.json").write_text("old")
    locked[0] = 99
    assert hook_context.atomic_write_bytes(tmp_path / "state.json", b"new") is False
    assert [p.name for p in tmp_path.iterdir()] == ["state.json"]
    assert (tmp_path / "state.json").read_text() == "old"
