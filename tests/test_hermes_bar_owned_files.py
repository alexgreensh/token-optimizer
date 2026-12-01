"""The Hermes Desktop bar installer writes only inside its verified package folder
and removes only what it wrote. Calls hermes_desktop_bar directly (no CLI child)."""

from __future__ import annotations

import hashlib
import os
import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "skills" / "token-optimizer" / "scripts"))

import hermes_desktop_bar as bar  # noqa: E402

posix_only = pytest.mark.skipif(os.name == "nt", reason="creating links needs privileges on Windows")


@pytest.fixture()
def hermes(tmp_path, monkeypatch):
    for name in ("HOME", "CLAUDE_CONFIG_DIR", "CODEX_HOME", "TOKEN_OPTIMIZER_PLUGIN_DATA"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(name, str(tmp_path / name))
    root = tmp_path / "hermes"
    (root / "plugins").mkdir(parents=True)
    return root


def _installed(root: Path) -> Path:
    return bar.bar_install_dir(root)


def test_the_asset_notice_ships_inside_the_package(hermes):
    bar.install_bar(ROOT, hermes)
    notice = _installed(hermes) / "HERMES-ASSET-LICENSE.txt"
    assert "MIT License" in notice.read_text(encoding="utf-8")
    assert "HERMES-ASSET-LICENSE.txt" in (_installed(hermes) / "desktop" / "plugin.js").read_text(encoding="utf-8")


@posix_only
def test_a_linked_destination_folder_is_refused_and_nothing_outside_is_written(hermes, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "plugin.js").write_text("KEEP", encoding="utf-8")
    bar.install_bar(ROOT, hermes)  # owned, so only the link stops the next install
    target = _installed(hermes)
    shutil.rmtree(target / "desktop")
    (target / "desktop").symlink_to(outside)
    with pytest.raises(ValueError, match="link"):
        bar.install_bar(ROOT, hermes)
    assert (outside / "plugin.js").read_text(encoding="utf-8") == "KEEP"
    (target / "desktop").unlink()
    shutil.rmtree(target)
    target.symlink_to(outside)
    with pytest.raises(ValueError, match="link"):
        bar.install_bar(ROOT, hermes)
    assert sorted(p.name for p in outside.iterdir()) == ["plugin.js"]


@posix_only
def test_a_linked_or_hard_linked_destination_file_is_never_written_through(hermes, tmp_path):
    victim = tmp_path / "victim.txt"
    victim.write_text("KEEP", encoding="utf-8")
    bar.install_bar(ROOT, hermes)
    dst = _installed(hermes) / "dashboard" / "plugin_api.py"
    dst.unlink()
    dst.symlink_to(victim)
    with pytest.raises(ValueError, match="link"):
        bar.install_bar(ROOT, hermes)
    assert victim.read_text(encoding="utf-8") == "KEEP"
    dst.unlink()
    os.link(victim, dst)
    result = bar.install_bar(ROOT, hermes)  # not the bytes we wrote: kept, never written through
    assert victim.read_text(encoding="utf-8") == "KEEP"
    assert dst.read_text(encoding="utf-8") == "KEEP"
    assert result["bar_kept"] == ["dashboard/plugin_api.py"]


def test_uninstall_leaves_a_package_this_installer_did_not_write(hermes):
    target = _installed(hermes)
    (target / "desktop").mkdir(parents=True)
    (target / "desktop" / "plugin.js").write_text("someone else's", encoding="utf-8")
    result = bar.uninstall_bar(hermes)
    assert result["bar_action"] == "not-owned"
    assert (target / "desktop" / "plugin.js").read_text(encoding="utf-8") == "someone else's"


def test_uninstall_removes_only_owned_unchanged_files(hermes):
    bar.install_bar(ROOT, hermes)
    target = _installed(hermes)
    (target / "notes.md").write_text("mine", encoding="utf-8")
    (target / "desktop" / "plugin.js.bak").write_text("backup", encoding="utf-8")
    (target / "plugin.yaml").write_text("edited by hand", encoding="utf-8")
    cache = target / "dashboard" / "__pycache__"
    cache.mkdir()
    (cache / "plugin_api.cpython-311.pyc").write_bytes(b"\0")
    result = bar.uninstall_bar(hermes)
    assert result["bar_action"] == "partly-removed"
    assert result["bar_kept"] == ["plugin.yaml"]
    left = sorted(p.relative_to(target).as_posix() for p in target.rglob("*"))
    assert left == ["desktop", "desktop/plugin.js.bak", "notes.md", "plugin.yaml"]
    # Nothing is owned any more: a second uninstall touches nothing.
    assert bar.uninstall_bar(hermes)["bar_action"] == "not-owned"
    assert (target / "notes.md").exists()


def test_a_clean_install_uninstalls_completely_and_records_hashes(hermes):
    bar.install_bar(ROOT, hermes)
    owned = bar._read_record(hermes)
    assert set(owned) == set(bar.BAR_FILES)
    payload = bar.bar_payload_dir(ROOT)
    assert all(owned[rel] == hashlib.sha256((payload / rel).read_bytes()).hexdigest() for rel in bar.BAR_FILES)
    assert bar.uninstall_bar(hermes, dry_run=True)["bar_action"] == "would-remove"
    assert bar.uninstall_bar(hermes)["bar_action"] == "removed"
    assert not _installed(hermes).exists()
    assert bar._read_record(hermes) == {}
    assert bar.uninstall_bar(hermes)["bar_action"] == "not-found"


@posix_only
def test_uninstall_refuses_a_linked_package_folder_even_when_unowned(hermes, tmp_path):
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "keep.txt").write_text("user data", encoding="utf-8")
    _installed(hermes).symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match="link"):
        bar.uninstall_bar(hermes)
    assert (outside / "keep.txt").read_text(encoding="utf-8") == "user data"


def _tree(root: Path) -> dict:
    return {p.relative_to(root).as_posix(): p.read_bytes() if p.is_file() else None for p in root.rglob("*")}


@pytest.mark.parametrize("dry_run", [True, False])
def test_a_non_empty_folder_without_a_record_is_refused_before_any_write(hermes, dry_run):
    target = _installed(hermes)
    (target / "desktop").mkdir(parents=True)
    (target / "plugin.yaml").write_text("name: someone-elses-bar\n", encoding="utf-8")
    (target / "desktop" / "plugin.js").write_text("// invented local build", encoding="utf-8")
    before = _tree(hermes)
    with pytest.raises(ValueError) as err:
        bar.install_bar(ROOT, hermes, dry_run=dry_run)
    message = str(err.value)
    assert str(target) in message
    assert "ownership record" in message and "by hand" in message and "--desktop-bar" in message
    assert _tree(hermes) == before  # no package file and no ownership record written
    assert bar._read_record(hermes) == {}


def test_an_empty_existing_folder_still_installs(hermes):
    _installed(hermes).mkdir()
    assert bar.install_bar(ROOT, hermes, dry_run=True)["bar_action"] == "would-install"
    assert bar.install_bar(ROOT, hermes)["bar_action"] == "installed"
    assert set(bar._read_record(hermes)) == set(bar.BAR_FILES)


def test_a_reinstall_replaces_our_unchanged_files_and_keeps_edited_ones(hermes):
    bar.install_bar(ROOT, hermes)
    target, payload = _installed(hermes), bar.bar_payload_dir(ROOT)
    # plugin.yaml as an earlier version wrote it (recorded); plugin.js edited by hand since.
    (target / "plugin.yaml").write_text("name: earlier\n", encoding="utf-8")
    owned = bar._read_record(hermes)
    bar._write_record(hermes, {**owned, "plugin.yaml": hashlib.sha256(b"name: earlier\n").hexdigest()})
    (target / "desktop" / "plugin.js").write_text("// edited", encoding="utf-8")
    assert bar.install_bar(ROOT, hermes, dry_run=True)["bar_action"] == "would-install"
    result = bar.install_bar(ROOT, hermes)
    assert result["bar_action"] == "installed" and result["bar_kept"] == ["desktop/plugin.js"]
    assert (target / "plugin.yaml").read_bytes() == (payload / "plugin.yaml").read_bytes()
    assert (target / "desktop" / "plugin.js").read_text(encoding="utf-8") == "// edited"
    # The edit stays unowned by the new bytes, so uninstall keeps it too.
    assert bar._read_record(hermes)["desktop/plugin.js"] == owned["desktop/plugin.js"]
    assert bar.uninstall_bar(hermes)["bar_kept"] == ["desktop/plugin.js"]


@pytest.mark.skipif(not bar._FDS, reason="writes go through held folder handles only where dir_fd exists")
def test_a_folder_swapped_in_after_the_check_is_never_written(hermes, tmp_path, monkeypatch):
    target = _installed(hermes)
    checked = tmp_path / "checked-folder"
    real_check = bar._refuse_unowned

    def check_then_swap(pkg, owned):
        real_check(pkg, owned)
        target.rename(checked)  # the folder that passed the check, still held open
        (target / "desktop").mkdir(parents=True)
        (target / "desktop" / "plugin.js").write_text("// invented, not ours", encoding="utf-8")

    monkeypatch.setattr(bar, "_refuse_unowned", check_then_swap)
    bar.install_bar(ROOT, hermes)
    assert sorted(p.relative_to(target).as_posix() for p in target.rglob("*")) == ["desktop", "desktop/plugin.js"]
    assert (target / "desktop" / "plugin.js").read_text(encoding="utf-8") == "// invented, not ours"
    assert all((checked / rel).is_file() for rel in bar.BAR_FILES)


def test_uninstall_of_an_unrecorded_folder_points_to_an_earlier_version_and_hand_removal(hermes):
    target = _installed(hermes)
    target.mkdir()
    (target / "plugin.yaml").write_text("name: token-optimizer-bar\n", encoding="utf-8")
    result = bar.uninstall_bar(hermes)
    assert result["bar_action"] == "not-owned"
    assert str(target) in result["bar_detail"]
    assert "earlier" in result["bar_detail"] and "by hand" in result["bar_detail"]
    assert (target / "plugin.yaml").exists()
