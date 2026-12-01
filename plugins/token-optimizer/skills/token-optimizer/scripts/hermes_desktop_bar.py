"""The experimental Token Optimizer bar for Hermes Desktop: install, remove, status.

The bar is a Hermes "unified package" (one folder with ``plugin.yaml``, an
empty agent half ``__init__.py`` that Hermes's loader requires, a
``dashboard/`` backend and a ``desktop/plugin.js`` half) installed beside the
main plugin as ``$HERMES_HOME/plugins/token-optimizer-bar/``. Hermes Desktop
copies the desktop half into ``desktop-plugins/`` by itself and removes that
copy when the package folder disappears, so this module never writes there.

It is opt-in twice, as Hermes requires: the backend loads only when
``token-optimizer-bar`` is in ``plugins.enabled``, and the desktop half stays
off until the user turns it on in Capabilities > Plugins.
"""

from __future__ import annotations

import shutil
from pathlib import Path

BAR_NAME = "token-optimizer-bar"
# Every file the package ships, relative to its folder. Nothing else is copied.
BAR_FILES = ("__init__.py", "plugin.yaml", "dashboard/manifest.json", "dashboard/plugin_api.py", "desktop/plugin.js")


def bar_payload_dir(repo_root: Path) -> Path:
    return repo_root / "hermes" / "desktop" / BAR_NAME


def bar_install_dir(hermes_root: Path) -> Path:
    return hermes_root / "plugins" / BAR_NAME


def _inside(path: Path, parent: Path) -> bool:
    try:
        return path.resolve(strict=False).is_relative_to(parent.resolve(strict=False))
    except (OSError, ValueError):
        return False


def install_bar(repo_root: Path, hermes_root: Path, *, dry_run: bool = False) -> dict:
    """Copy the bar package into Hermes's plugins dir. Raises ValueError on failure."""
    payload = bar_payload_dir(repo_root)
    missing = [rel for rel in BAR_FILES if not (payload / rel).is_file()]
    if missing:
        raise ValueError(f"Hermes Desktop bar files missing from {payload}: {', '.join(missing)}.")
    target = bar_install_dir(hermes_root)
    if not _inside(target, hermes_root) or target.is_symlink():
        raise ValueError(f"{target} escapes {hermes_root}")
    details = {"bar_dir": str(target), "bar_files": list(BAR_FILES)}
    if dry_run:
        return {**details, "bar_action": "would-install"}
    try:
        for rel in BAR_FILES:
            dst = target / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(payload / rel, dst)
    except OSError as exc:
        raise ValueError(f"Could not install the Hermes Desktop bar into {target}: {exc}.") from exc
    return {**details, "bar_action": "installed"}


def uninstall_bar(hermes_root: Path, *, dry_run: bool = False) -> dict:
    """Remove the bar package. Hermes Desktop then drops its own desktop copy."""
    target = bar_install_dir(hermes_root)
    details = {"bar_dir": str(target), "bar_existed": target.exists()}
    if not target.exists():
        return {**details, "bar_action": "not-found"}
    if target.is_symlink() or not _inside(target, hermes_root):
        raise ValueError(f"{target} is a link or escapes {hermes_root}; remove it by hand.")
    if dry_run:
        return {**details, "bar_action": "would-remove"}
    try:
        shutil.rmtree(target)
    except OSError as exc:
        raise ValueError(f"Could not remove {target}: {exc}. Stop Hermes first, then re-run --uninstall.") from exc
    return {**details, "bar_action": "removed"}


def bar_status(repo_root: Path, hermes_root: Path, enabled_in_config: bool) -> dict:
    """What hermes-doctor reports: installed, current with this checkout, allow-listed."""
    target = bar_install_dir(hermes_root)
    if not target.exists():
        return {"installed": False, "state": "not-installed",
                "detail": "Experimental Hermes Desktop bar not installed (opt-in: hermes-install --desktop-bar)."}
    payload = bar_payload_dir(repo_root)
    missing = [rel for rel in BAR_FILES if not (target / rel).is_file()]
    stale = [rel for rel in BAR_FILES if rel not in missing and (payload / rel).is_file()
             and (payload / rel).read_bytes() != (target / rel).read_bytes()]
    if missing:
        state, detail = "broken", f"bar package is missing {', '.join(missing)}; re-run hermes-install --desktop-bar."
    elif stale:
        state, detail = "stale", f"bar files differ from this checkout ({', '.join(stale)}); re-run hermes-install --desktop-bar."
    elif not enabled_in_config:
        state, detail = "not-enabled", f"bar installed but '{BAR_NAME}' is not in plugins.enabled, so its backend does not load."
    else:
        state, detail = "installed", ("bar installed and allow-listed. Turn it on in Hermes Desktop > Capabilities > Plugins; "
                                      "this check cannot see the desktop toggle.")
    return {"installed": True, "state": state, "detail": detail, "missing": missing, "stale": stale}


def desktop_bar_checks() -> list[dict[str, str]]:
    """hermes-doctor's row for the bar: opt-in, so absent is fine."""
    from hermes_install import _config_path, _enabled_in_text, _repo_root  # noqa: PLC0415 (it imports this module)
    from runtime_env import hermes_home  # noqa: PLC0415
    hermes_root = hermes_home()
    try:
        enabled = _enabled_in_text(_config_path(hermes_root).read_text(encoding="utf-8"), BAR_NAME)
    except OSError:
        enabled = False
    result = bar_status(_repo_root(), hermes_root, enabled)
    status = {"not-installed": "OK", "installed": "OK", "not-enabled": "WARN", "stale": "WARN"}.get(result["state"], "FAIL")
    return [{"status": status, "name": "Desktop bar (experimental)", "detail": result["detail"]}]
