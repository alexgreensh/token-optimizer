#!/usr/bin/env python3
"""Token Optimizer — Google Antigravity adapter installer.

Wires Token Optimizer into an Antigravity (CLI ``agy``, Antigravity 2.0 app,
or IDE) setup as a USER-LEVEL PLUGIN directory:

1. Copies the adapter payload modules into
   ``<home>/config/plugins/token-optimizer/`` so the hook bridge runs from a
   stable path that survives repo moves.
2. Writes ``hooks.json`` and ``plugin.json`` inside that plugin directory —
   never touching the user-owned ``<home>/config/hooks.json``, ``config.json``,
   or any ``settings.json``.
3. Records consent in ``<home>/token-optimizer/config.json`` (R20).

Idempotent: re-running refreshes the payload and rewrites OUR files only.
Uninstall removes only the plugin directory; conversation data and trends stay.

Usage:
    python3 antigravity_install.py install [--dry-run]
    python3 antigravity_install.py uninstall [--dry-run]
"""

from __future__ import annotations

import argparse
import json
import os
import stat as _stat
import shutil
import sys
from pathlib import Path

_SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(_SCRIPT_DIR))

import adapter_hook_command  # noqa: E402
from py_trust import py_path_is_trusted, py_trust_reason  # noqa: E402
from runtime_env import antigravity_home, measure_cli as _measure_cli, with_measure_cli as _hint  # noqa: E402

HOOK_NAME = "token-optimizer"
PRE_TIMEOUT_SEC = 10
STOP_TIMEOUT_SEC = 15

# Consent flag recorded in <home>/token-optimizer/config.json. The bridge and
# the rollup are no-ops until it is true (R20).
CONSENT_KEY = "antigravity_consent"

# Modules the bridge needs at runtime, copied next to it so the installed hook
# never depends on the repo checkout location. antigravity_session is NOT here:
# it is only imported by measure.py's collector, which runs from the checkout
# via the measure-path locator, never from the plugin directory.
_PAYLOAD_MODULES = (
    "antigravity_hook_bridge.py",
    "antigravity_proto.py",
    "antigravity_state.py",
    "runtime_env.py",
    "plugin_env.py",
    "bash_hook.py",
    "bash_compress.py",
    "adapter_bash_compress.py",
    "devin_hooks.py",
    "refetch_fingerprint.py",
    "post_run_classify.py",
    "preserved_reinject.py",
    "bash_search_results.py",
    "command_compress_extra.py",
    "visibility_rule.py",
    "emit_safety_gate.py",
    # Dependency-free whitelist gate shared by bash_hook + bash_compress.
    "bash_whitelist.py",
    "command_filters.py",
    # The 3.9/3.10 TOML parser command_filters lazy-imports when tomllib is
    # absent; without it load_filters() silently returns an empty config.
    "_tomli.py",
    "spawn_utils.py",
    "utf8_io.py",
    # credential_patterns: bash_compress's credential-preservation patterns
    # (the inline fallback misses e.g. ghp_/github_pat_ tokens, #171).
    "credential_patterns.py",
    # credential_patterns imports this at module import time (URL family split
    # under the 1,000-line ratchet); missing = import failure in the payload.
    "credential_url_patterns.py",
)


def _py_trust_reason(p: str) -> str | None:
    """None when trusted, else a short human-readable rejection reason."""
    return py_trust_reason(p)


def _py_path_is_trusted(p: str) -> bool:
    """Trusted iff the interpreter's bytes are admin-owned (euid or root) and
    not group/other-writable, and its dir is not world-writable and not
    group-writable by a third party. Pure stat, never runs the target. On
    Windows, stat ownership is unreliable under Git-Bash, so require only that
    the path is a real file."""
    return py_path_is_trusted(p)


def _resolve_safe_python() -> str:
    """An ABSOLUTE, trusted python for the persisted Antigravity hook command.

    Never emit a bare "python3": that string is resolved via $PATH every time
    the hook fires, so a hijacked PATH entry runs attacker code. Resolution
    order:
      1. TOKEN_OPTIMIZER_PYTHON, if it names a trusted file;
      2. sys.executable (absolute path baked in ONCE) -- but only through the
         same trust gate: a writable venv interpreter must never be persisted;
      3. a $PATH search, accepting only a candidate that passes the gate.
    The RESOLVED realpath is persisted, not abspath: the gate validated
    realpath(cand) (the symlink target + its parent dir), so persisting the
    original symlink path would leave a swap window between install and hook
    fire. Raises RuntimeError rather than persist an unsafe command.
    """
    override = os.environ.get("TOKEN_OPTIMIZER_PYTHON", "").strip()
    candidates = []
    if override:
        candidates.append(("TOKEN_OPTIMIZER_PYTHON", override))
    if sys.executable:
        candidates.append(("sys.executable", sys.executable))
    for name in ("python3", "python"):
        cand = shutil.which(name)
        if cand:
            candidates.append((name, cand))
    for _label, cand in candidates:
        if _py_path_is_trusted(cand):
            return os.path.realpath(cand)
    reasons = [f"{label}={cand}: {_py_trust_reason(cand)}"
               for label, cand in candidates]
    raise RuntimeError(
        "no trusted python interpreter found for the Antigravity hook; "
        "set TOKEN_OPTIMIZER_PYTHON to an absolute python3 path and re-run install. "
        "Candidates: " + "; ".join(reasons)
    )


def plugin_dir(home: Path) -> Path:
    return home / "config" / "plugins" / HOOK_NAME


def data_dir(home: Path) -> Path:
    return home / "token-optimizer"


def _is_windows() -> bool:
    return os.name == "nt"


def _hooks_config(bridge_path: Path) -> dict:
    """hooks.json per the Antigravity hooks contract (builtin agy-customizations
    docs): a JSON object keyed by hook NAME; PreToolUse uses a matcher group,
    SessionStart/PreInvocation/Stop are flat handler lists."""
    py = _resolve_safe_python()

    def cmd(event: str, timeout: int) -> dict:
        return {
            "type": "command",
            # -E -s: ignore PYTHONPATH + user site so an inherited env cannot
            # hijack payload imports (R16). The runtime is pinned (env prefix on
            # POSIX, set by the bridge itself on Windows) so the bridge never
            # process-scans on the hot path.
            "command": adapter_hook_command.build(
                py, str(bridge_path), event, runtime="antigravity", python_flags=("-E", "-s")),
            "timeout": timeout,
        }

    hooks = {
        "SessionStart": [cmd("session-start", PRE_TIMEOUT_SEC)],
        "PreInvocation": [cmd("pre-invocation", PRE_TIMEOUT_SEC)],
        "Stop": [cmd("stop", STOP_TIMEOUT_SEC)],
    }
    if not _is_windows():
        # Only the run_command tool is rewritten; the matcher keeps every
        # other tool call out of the bridge's hot path entirely. Windows is
        # not registered at all: the bridge never rewrites there, so the hook
        # would only add a Python launch (and a chance to fail) to every
        # shell command for nothing.
        hooks = {
            "PreToolUse": [
                {"matcher": "run_command", "hooks": [cmd("pre-tool-use", PRE_TIMEOUT_SEC)]},
            ],
            **hooks,
        }
    return {HOOK_NAME: hooks}


def _ensure_config_dir_permissions(path: Path) -> None:
    """Create a directory 0o700 (private data dir). Never follows symlinks."""
    try:
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(path, 0o700)
    except OSError as exc:
        raise RuntimeError(f"failed to create {path}: {exc}") from exc


def _write_consent(home: Path) -> None:
    """Record the consent flag in <home>/token-optimizer/config.json (R20)."""
    dd = data_dir(home)
    _ensure_config_dir_permissions(dd)
    config_path = dd / "config.json"
    cfg: dict = {}
    try:
        if config_path.is_file():
            cfg = json.loads(config_path.read_text(encoding="utf-8"))
            if not isinstance(cfg, dict):
                cfg = {}
    except (OSError, json.JSONDecodeError, ValueError):
        cfg = {}
    cfg[CONSENT_KEY] = True
    cfg["antigravity_session_start_hook_installed"] = True
    try:
        config_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
    except OSError as exc:
        raise RuntimeError(
            f"failed to write consent record {config_path}: {exc}"
        ) from exc


def install(*, dry_run: bool = False, home: Path | None = None) -> dict:
    """Install the adapter. Returns a summary dict of actions taken."""
    root = home if home is not None else antigravity_home()
    actions = {
        "copied": [],
        "plugin_dir": None,
        "consent": None,
        "skipped": [],
        "dry_run": dry_run,
    }

    pdir = plugin_dir(root)
    # One lstat, not exists()+is_dir(): a concurrent installer can move the
    # directory aside between two stat calls, and the second one would then
    # report "not a directory" for a path that simply vanished.
    try:
        _pdir_st = os.lstat(pdir)
    except FileNotFoundError:
        _pdir_st = None
    if _pdir_st is not None and (
        _stat.S_ISLNK(_pdir_st.st_mode) or not _stat.S_ISDIR(_pdir_st.st_mode)
    ):
        raise RuntimeError(
            f"{pdir} exists but is not a directory — refusing to install. "
            "Move it aside and re-run."
        )
    if _pdir_st is not None:
        try:
            resolved = pdir.resolve(strict=False)
            if not resolved.is_relative_to(root.resolve(strict=False)):
                raise RuntimeError(
                    f"{pdir} resolves outside the Antigravity home — refusing to install."
                )
        except (OSError, ValueError):
            raise RuntimeError(f"{pdir} is unsafe — refusing to install.")

    # Resolve/validate the payload before writing anything.
    for name in _PAYLOAD_MODULES:
        src = _SCRIPT_DIR / name
        if not src.is_file():
            actions["skipped"].append(name)
    if actions["skipped"]:
        raise RuntimeError(
            "missing payload modules in this checkout: "
            f"{actions['skipped']} — refusing to wire hooks against an incomplete bridge."
        )

    if not dry_run:
        # Build the payload in a staging dir and swap it in atomically. Two
        # concurrent installs (or an install racing a reader) must never see a
        # half-copied plugin dir: hooks.json and plugin.json would register
        # against a partial payload and the bridge would fail on every fire.
        import tempfile
        _ensure_config_dir_permissions(pdir.parent)
        staging = Path(tempfile.mkdtemp(prefix=f".{pdir.name}.stage.", dir=str(pdir.parent)))
        trash_dirs: list[Path] = []
        staging_moved = False
        try:
            try:
                for name in _PAYLOAD_MODULES:
                    src = _SCRIPT_DIR / name
                    shutil.copy2(src, staging / name)
                    actions["copied"].append(name)

                # measure-path locator: name the checkout's measure.py (KTD5).
                (staging / "measure-path").write_text(
                    str(_SCRIPT_DIR / "measure.py") + "\n", encoding="utf-8"
                )

                # Write hooks.json, then plugin.json LAST so a partial payload
                # never registers hooks (R1/U5). The commands name the FINAL
                # plugin dir: the staging dir is renamed away below.
                (staging / "hooks.json").write_text(
                    json.dumps(_hooks_config(pdir / "antigravity_hook_bridge.py"), indent=2)
                    + "\n",
                    encoding="utf-8",
                )
                (staging / "plugin.json").write_text(
                    json.dumps({"name": HOOK_NAME}, indent=2) + "\n", encoding="utf-8"
                )
                os.chmod(staging, 0o700)
            except OSError as exc:
                raise RuntimeError(f"failed staging plugin payload: {exc}") from exc

            # Swap: move any existing dir aside, move staging in. Concurrent
            # installers interleave the two renames, so a losing os.replace
            # (target re-populated between exists-check and rename) retries
            # until it wins or the budget is spent.
            last_swap_error: OSError | None = None
            for _attempt in range(10):
                if pdir.exists():
                    trash = pdir.parent / f".{pdir.name}.old.{os.getpid()}.{_attempt}"
                    try:
                        os.replace(pdir, trash)
                    except FileNotFoundError:
                        pass  # another installer moved it aside first
                    except OSError as exc:
                        raise RuntimeError(f"failed activating plugin dir: {exc}") from exc
                    trash_dirs.append(trash)
                try:
                    os.replace(staging, pdir)
                    staging_moved = True
                    break
                except OSError as exc:
                    last_swap_error = exc
            if not staging_moved:
                raise RuntimeError(f"failed activating plugin dir: {last_swap_error}")
        finally:
            for trash in trash_dirs:
                if trash.exists():
                    shutil.rmtree(trash, ignore_errors=True)
            if not staging_moved:
                shutil.rmtree(staging, ignore_errors=True)

        _write_consent(root)
        actions["consent"] = str(data_dir(root) / "config.json")

    actions["plugin_dir"] = str(pdir)
    return actions


def uninstall(*, dry_run: bool = False, home: Path | None = None) -> dict:
    """Remove ONLY what install() created (the plugin directory). Session data
    and trends stay in place (R3)."""
    root = home if home is not None else antigravity_home()
    pdir = plugin_dir(root)
    actions = {"removed": [], "dry_run": dry_run}
    if pdir.exists() or pdir.is_symlink():
        if not dry_run:
            # rmtree on the symlink itself raises; rmdir is used for symlinks.
            try:
                if pdir.is_symlink() or pdir.is_file():
                    pdir.unlink()
                else:
                    shutil.rmtree(pdir)
            except OSError as exc:
                raise RuntimeError(f"failed removing {pdir}: {exc}") from exc
        actions["removed"].append(str(pdir))
    return actions


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("install", "uninstall"))
    parser.add_argument("--dry-run", action="store_true")
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.action == "install":
            result = install(dry_run=args.dry_run)
            verb = "Would install" if args.dry_run else "Installed"
            print(f"{verb} Token Optimizer for Google Antigravity.")
            print(f"  Plugin directory: {result['plugin_dir']}")
            if not args.dry_run:
                print(f"  Modules: {len(result['copied'])} copied")
                print(f"  Consent: {result['consent']}")
            print(_hint("  Run `python3 measure.py antigravity-doctor` to verify readiness."))
        else:
            result = uninstall(dry_run=args.dry_run)
            verb = "Would remove" if args.dry_run else "Removed"
            for item in result["removed"] or ["(nothing installed)"]:
                print(f"{verb}: {item}")
            if not args.dry_run and result["removed"]:
                print(
                    "  Note: <home>/config/config.json may keep a stale `plugins` "
                    "entry, which Antigravity ignores once the plugin dir is gone."
                )
        return 0
    except RuntimeError as exc:
        print(f"[Token Optimizer] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
