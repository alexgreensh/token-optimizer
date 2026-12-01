#!/usr/bin/env python3
"""Token Optimizer — JCode installer.

Wires the observer bridge into jcode's lifecycle hooks
(github.com/1jehuang/jcode @ fad78080, ``docs/HOOKS.md``,
``crates/jcode-config-types/src/lib.rs`` ``HooksConfig``):

1. Copies the bridge modules into ``<jcode_home>/token-optimizer/plugin/``.
2. Adds one command to each of ``turn_end``, ``session_start`` and
   ``session_end`` in the ``[hooks]`` table of ``<jcode_home>/config.toml``.
   jcode accepts a string or an array of strings per key and runs every entry,
   so existing hooks are kept: a string becomes an array holding it plus ours.

The config edit is text-preserving (comments and other tables stay as they
are) and is verified before anything is written: the new text is parsed and
must equal the old document except for the three managed keys. Any doubt
(``hooks`` written as an inline table or dotted keys, a value that is not a
string or array of strings, a parse mismatch) refuses with the exact lines to
add by hand. The old file is copied to ``<jcode_home>/token-optimizer/backups/``
first.

jcode runs hook commands directly, not through a shell, so the command is a
plain argv in jcode's shell-style quoting: absolute python, bridge path, event.

Ownership is exact: a command is ours only when its bridge path is, after
resolving links, this home's own ``token-optimizer/plugin/jcode_hook_bridge.py``
and its event is the key it sits under. Another profile's bridge is never
touched. A key whose managed command does not change keeps its text as written.
Uninstall removes those commands, then the three installed modules by name, and
the plugin folder only when nothing else is left in it. The turn ledger stays.

The home is pinned once per run (absolute, link resolved). The bridge records
into the home it is installed in, so ``--home`` holds when the hook runs.

Containment (jcode_state.check_contained): every folder from the jcode home
down to what is written, locked or deleted must be a real folder, never a
symlink or junction; the home itself may be a link. Anything else refuses
with exit 1 before config.toml, the lock or the plugin dir is touched.

Usage:
    python3 jcode_install.py install [--dry-run] [--home DIR]
    python3 jcode_install.py uninstall [--dry-run] [--home DIR]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import shlex
import shutil
import sys
import time
from contextlib import contextmanager
from pathlib import Path

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import jcode_state as state  # noqa: E402

EVENTS = ("turn_end", "session_start", "session_end")
BRIDGE_NAME = "jcode_hook_bridge.py"
PAYLOAD_MODULES = ("jcode_hook_bridge.py", "jcode_state.py", "runtime_env.py")
MANIFEST_NAME = "plugin-manifest.json"  # sha256 of each payload file as installed
ENV_OVERRIDES = {e: "JCODE_HOOK_" + e.upper() for e in EVENTS}

_HEADER_RE = re.compile(r"^\s*\[\s*hooks\s*\]\s*(#.*)?$")
_ANY_HEADER_RE = re.compile(r"^\s*\[")


def _toml_loads(text: str) -> dict:
    try:
        import tomllib
        return tomllib.loads(text)
    except ImportError:
        import _tomli
        return _tomli.loads(text)


def _resolve_safe_python() -> str:
    """An absolute python that passes py_trust; never a bare ``python3``."""
    from py_trust import py_exec_trust_reason

    candidates = []
    override = os.environ.get("TOKEN_OPTIMIZER_PYTHON", "").strip()
    if override:
        candidates.append(override)
    if sys.executable:
        candidates.append(sys.executable)
    for name in ("python3", "python"):
        found = shutil.which(name)
        if found:
            candidates.append(found)
    # The resolved path is what the hook runs, so every folder on its way
    # (not only the last one) must pass the owner and write rules.
    for cand in candidates:
        if py_exec_trust_reason(os.path.realpath(cand)) is None:
            return _prefer_pythonw(os.path.realpath(cand),
                                   trusted=lambda c: py_exec_trust_reason(c) is None)
    raise RuntimeError(
        "no trusted python interpreter found for the JCode hook; set TOKEN_OPTIMIZER_PYTHON "
        "to an absolute python3 path and re-run. Candidates: "
        + "; ".join(f"{c}: {py_exec_trust_reason(os.path.realpath(c))}" for c in candidates))


def _prefer_pythonw(python: str, *, windows: bool | None = None, in_venv: bool | None = None,
                    trusted=None) -> str:
    """On Windows, use a trusted sibling ``pythonw.exe`` so a hook never flashes
    a console. Safe because the hook needs no stdout: jcode spawns observers
    with stdin/stdout/stderr null (hooks.rs ``dispatch_observer``) and the
    bridge prints nothing. Skipped in a venv (its pythonw is a launcher stub
    that re-resolves the base interpreter) and for the WindowsApps alias."""
    windows = (os.name == "nt") if windows is None else windows
    in_venv = (sys.prefix != getattr(sys, "base_prefix", sys.prefix)) if in_venv is None else in_venv
    if not windows or in_venv:
        return python
    norm = python.replace("\\", "/")
    if "/windowsapps/" in norm.lower():
        return python
    head, _sep, name = norm.rpartition("/")
    if name.lower() != "python.exe":
        return python
    if not head:
        return python
    # Same directory, original separator kept (norm only swapped slashes).
    sibling = python[: len(head) + 1] + "pythonw.exe"
    if trusted is None:
        from py_trust import py_exec_trust_reason
        trusted = lambda c: py_exec_trust_reason(c) is None  # noqa: E731
    if os.path.isfile(sibling) and trusted(sibling):
        return sibling
    return python


def hook_command(python: str, bridge: Path, event: str) -> str:
    # shlex.quote output is valid input for jcode's parse_hook_command
    # (single quotes keep backslashes literal, so Windows paths survive).
    return " ".join((shlex.quote(python), shlex.quote(str(bridge)), event))


def _canon(path) -> str:
    return os.path.normcase(os.path.realpath(str(path)))


def bridge_path(home: Path) -> Path:
    return state.plugin_dir(home) / BRIDGE_NAME


def is_ours(command, bridge, event=None) -> bool:
    """True only for the exact shape install writes, ``<python> <bridge> <event>``,
    where ``<bridge>`` is this home's bridge (same file after resolving links)
    and ``<event>`` is ``event`` when given. Another profile's bridge, or a
    foreign command that merely mentions the file name, is never ours."""
    if not isinstance(command, str):
        return False
    try:
        parts = shlex.split(command)
    except ValueError:
        return False
    if len(parts) != 3 or parts[2] not in EVENTS or (event is not None and parts[2] != event):
        return False
    if Path(parts[1].replace("\\", "/")).name != BRIDGE_NAME:
        return False
    return _canon(parts[1]) == _canon(bridge)


def _as_list(key: str, value) -> list:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, list) and all(isinstance(v, str) for v in value):
        return list(value)
    raise RuntimeError(f"[hooks].{key} is neither a string nor an array of strings")


def _toml_str(value: str) -> str:
    if "'" not in value and "\n" not in value and "\r" not in value:
        return "'" + value + "'"
    import json
    return json.dumps(value, ensure_ascii=True)


def _render(key: str, commands: list) -> str:
    return f"{key} = [" + ", ".join(_toml_str(c) for c in commands) + "]"


def _bracket_delta(line: str) -> int:
    """Net '[' minus ']' outside quoted strings and comments."""
    return _scan(line)[0]


def _comment(line: str) -> str:
    """The ``# ...`` comment of a line (outside strings), or ''."""
    at = _scan(line)[1]
    return line[at:].strip() if at is not None else ""


def _scan(line: str):
    depth, quote, escaped = 0, None, False
    for i, ch in enumerate(line):
        if quote:
            if escaped:
                escaped = False
            elif ch == "\\" and quote == '"':
                escaped = True
            elif ch == quote:
                quote = None
            continue
        if ch in "\"'":
            quote = ch
        elif ch == "#":
            return depth, i
        elif ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
    return depth, None


def _manual_lines(wanted: dict) -> str:
    return "[hooks]\n" + "\n".join(_render(k, v) for k, v in wanted.items() if v)


def plan_config(text: str, command_for, bridge) -> tuple[str, dict]:
    """Return (new_text, wanted) for the managed keys.

    ``command_for(event)`` gives our command, or None to remove ours (uninstall).
    ``bridge`` is this home's bridge path: only commands running it are ours.
    A key whose list does not change is kept exactly as written; when nothing
    changes the original text is returned.
    Raises RuntimeError (with manual instructions) when a safe edit is not certain.
    """
    try:
        doc = _toml_loads(text)
    except Exception as exc:
        raise RuntimeError(f"config.toml does not parse as TOML ({exc}); refusing to edit it") from exc
    hooks = doc.get("hooks", {})
    if not isinstance(hooks, dict):
        raise RuntimeError("config.toml `hooks` is not a table; refusing to edit it")
    wanted, before = {}, {}
    for event in EVENTS:
        before[event] = _as_list(event, hooks.get(event))
        current = [c for c in before[event] if not is_ours(c, bridge, event)]
        ours = command_for(event)
        wanted[event] = current + ([ours] if ours else [])
    if wanted == before:
        return text, wanted

    lines = text.splitlines()
    header = next((i for i, line in enumerate(lines) if _HEADER_RE.match(line)), None)
    if header is None and "hooks" in doc:
        raise RuntimeError(
            "config.toml defines `hooks` without a [hooks] table header (inline table or dotted "
            "keys); edit it by hand. Wanted:\n" + _manual_lines(wanted))
    if header is None:
        block = [_render(k, v) for k, v in wanted.items() if v]
        if not block:
            return text, wanted
        sep = "" if not text or text.endswith("\n\n") else ("\n" if text.endswith("\n") else "\n\n")
        new_text = text + sep + "[hooks]\n" + "\n".join(block) + "\n"
    else:
        # The table ends at the next [table] or [[array]] header.
        end = next((i for i in range(header + 1, len(lines)) if _ANY_HEADER_RE.match(lines[i])),
                   len(lines))
        keep = lines[:header + 1]
        body = lines[header + 1:end]
        out, i, placed = [], 0, set()
        key_re = {k: re.compile(rf"^\s*{k}\s*=") for k in EVENTS}
        while i < len(body):
            line = body[i]
            match = next((k for k, rx in key_re.items() if rx.match(line)), None)
            if match is None:
                out.append(line)
                i += 1
                continue
            start = i
            depth = _bracket_delta(line.split("=", 1)[1])
            i += 1
            while depth > 0 and i < len(body):
                depth += _bracket_delta(body[i])
                i += 1
            placed.add(match)
            if wanted[match] == before[match]:
                out.extend(body[start:i])  # unchanged: keep it as written
                continue
            comments = [_comment(raw) for raw in body[start:i]]
            out.extend(c for c in comments[:-1] if c)
            if wanted[match]:
                out.append(_render(match, wanted[match]) + (" " + comments[-1] if comments[-1] else ""))
            elif comments[-1]:
                out.append(comments[-1])
        missing = [_render(k, wanted[k]) for k in EVENTS if k not in placed and wanted[k]]
        new_lines = keep + missing + out + lines[end:]
        new_text = "\n".join(new_lines) + ("\n" if text.endswith("\n") or not text else "")

    _verify(doc, new_text, wanted)
    return new_text, wanted


def _verify(old_doc: dict, new_text: str, wanted: dict) -> None:
    try:
        new_doc = _toml_loads(new_text)
    except Exception as exc:
        raise RuntimeError(f"edited config would not parse ({exc}); nothing written. Add by hand:\n"
                           + _manual_lines(wanted)) from exc
    new_hooks = dict(new_doc.get("hooks", {}))
    old_hooks = dict(old_doc.get("hooks", {}))
    for event in EVENTS:
        if _as_list(event, new_hooks.pop(event, None)) != wanted[event]:
            raise RuntimeError(f"edited [hooks].{event} did not come out as planned; nothing written. "
                               "Add by hand:\n" + _manual_lines(wanted))
        old_hooks.pop(event, None)
    rest_old = {k: v for k, v in old_doc.items() if k != "hooks"}
    rest_new = {k: v for k, v in new_doc.items() if k != "hooks"}
    if rest_old != rest_new or old_hooks != new_hooks:
        raise RuntimeError("edit would change settings outside the three managed hook keys; "
                           "nothing written. Add by hand:\n" + _manual_lines(wanted))


@contextmanager
def _lock(home: Path):
    from hook_runtime import lease_lock

    lock_dir = state.data_dir(home)
    lock = lock_dir / ".install.lock"
    # The lock file lives in token-optimizer/: check that level (and the lock
    # file) before creating anything there, and again once the lease is held.
    real_dir = state.check_contained(home, lock_dir, final="dir")
    state.check_contained(home, lock, final="file")
    if state.HAS_DIR_FD:
        os.close(state.open_dir_chain(home, lock_dir, create=True))
    else:
        os.makedirs(real_dir, exist_ok=True)
        state.check_contained(home, lock_dir, final="dir")
    with lease_lock(real_dir / ".install.lock", acquire_timeout=5.0, lease_seconds=120.0,
                    cohort_throttle=False) as acquired:
        if not acquired:
            raise RuntimeError("another JCode install/uninstall is in progress; re-run in a moment")
        state.check_contained(home, lock_dir, final="dir")
        yield


def _check_tree(home: Path) -> None:
    """Every path install/uninstall touches, checked before anything changes."""
    for target, final in ((state.data_dir(home), "dir"), (state.plugin_dir(home), "dir"),
                          (state.data_dir(home) / "backups", "dir")):
        state.check_contained(home, target, final=final)
    for name in PAYLOAD_MODULES:
        state.check_contained(home, state.plugin_dir(home) / name, final="file")
    state.check_contained(home, _manifest_path(home), final="file")


def _manifest_path(home: Path) -> Path:
    return state.data_dir(home) / MANIFEST_NAME


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _read_manifest(home: Path) -> dict | None:
    """Our ownership record, {} when there is none, or None when the file there is
    not one we recognize: it is then kept as it is and proves nothing (H19)."""
    try:
        got = state.read_file(home, _manifest_path(home), max_bytes=1 << 16)
        data = json.loads(got[0]) if got else {}
    except (state.UnreadableError, ValueError, RecursionError):
        return None
    ours = isinstance(data, dict) and all(
        re.fullmatch(r"[a-z_]+\.py", k) and isinstance(v, str) and re.fullmatch(r"[0-9a-f]{64}", v)
        for k, v in data.items())
    return data if ours else None


def _payload_state(home: Path) -> tuple[dict, dict]:
    """(manifest, {name: digest of the file there now}) for the payload names
    present in the plugin folder. A file is ours only when its digest is the
    one recorded when we installed it; a matching name proves nothing."""
    present = {}
    for name in PAYLOAD_MODULES:
        try:
            got = state.read_file(home, state.plugin_dir(home) / name, max_bytes=_MAX_CONFIG_BYTES)
        except state.UnreadableError as exc:
            raise RuntimeError(f"cannot read {exc}; nothing was changed") from exc
        if got is not None:
            present[name] = _digest(got[0])
    return _read_manifest(home) or {}, present


def _install_conflicts(home: Path) -> None:
    """Refuse before anything is written when a payload name holds bytes we did
    not install (a user's own file, or our file edited since): those are kept."""
    manifest, present = _payload_state(home)
    foreign = [n for n, d in present.items()
               if d != manifest.get(n) and d != _digest((_SCRIPT_DIR / n).read_bytes())]
    if foreign:
        raise RuntimeError(
            f"{state.plugin_dir(home)} holds {', '.join(foreign)} that Token Optimizer did not "
            "install or that changed since; nothing was changed. Move them aside and re-run.")


_MAX_CONFIG_BYTES = 16 * 1024 * 1024


def _config_raw(home: Path, path: Path):
    """(bytes or None when absent, mode), read through one verified handle:
    a link (or junction) at config.toml or any level above refuses."""
    try:
        got = state.read_file(home, path, max_bytes=_MAX_CONFIG_BYTES)
    except state.UnreadableError as exc:
        raise RuntimeError(f"cannot read {path}: {exc}") from exc
    return (None, 0o600) if got is None else got


def _read_config(home: Path, path: Path) -> tuple[str, int]:
    raw, mode = _config_raw(home, path)
    try:
        return ("" if raw is None else raw.decode("utf-8")), mode
    except UnicodeDecodeError as exc:
        raise RuntimeError(f"cannot read {path}: {exc}") from exc


def _plan(home: Path, command_for) -> dict:
    """Validate and plan the config edit. Writes nothing; raises on any doubt."""
    _check_tree(home)
    cfg = state.config_path(home)
    raw, mode = _config_raw(home, cfg)
    try:
        text = "" if raw is None else raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise RuntimeError(f"cannot read {cfg}: {exc}") from exc
    new_text, wanted = plan_config(text, command_for, bridge_path(home))
    return {"cfg": cfg, "raw": raw, "text": text, "mode": mode, "new_text": new_text,
            "wanted": wanted}


def _apply(home: Path, command_for, dry_run: bool, plan: dict | None = None) -> dict:
    plan = plan if plan is not None else _plan(home, command_for)
    cfg, text, mode = plan["cfg"], plan["text"], plan["mode"]
    new_text, wanted = plan["new_text"], plan["wanted"]
    changed = new_text != text
    backup = None
    if changed and not dry_run:
        # JCode or an editor may have saved config.toml since it was planned:
        # never write over that edit (or its backup) from the older snapshot.
        if _config_raw(home, cfg)[0] != plan["raw"]:
            raise RuntimeError(f"{cfg} changed while this ran; it was not modified. Re-run.")
        # The backup is taken from the live file and the bytes are compared
        # again right before the one atomic replace (see replace_if_unchanged).
        name = f"config.toml.{int(time.time())}.{secrets.token_hex(4)}"
        backup = state.data_dir(home) / "backups" / name
        try:
            state.replace_if_unchanged(home, cfg, backup, plan["raw"], new_text.encode("utf-8"), mode)
        except state.SwapConflict as exc:
            raise RuntimeError(f"{exc}. Re-run.") from exc
        if plan["raw"] is None:
            backup = None
    return {"config": str(cfg), "changed": changed, "backup": str(backup) if backup else None,
            "hooks": wanted}


def _pin(home) -> Path:
    return state.pin_home(home if home is not None else state.jcode_home())


def install(*, dry_run: bool = False, home: Path | None = None) -> dict:
    home = _pin(home)
    missing = [m for m in PAYLOAD_MODULES if not (_SCRIPT_DIR / m).is_file()]
    if missing:
        raise RuntimeError(f"missing payload modules in this checkout: {missing}")
    python = _resolve_safe_python()
    plugin = state.plugin_dir(home)
    bridge = bridge_path(home)
    command_for = lambda e: hook_command(python, bridge, e)  # noqa: E731
    if dry_run:
        result, copied = _apply(home, command_for, True), list(PAYLOAD_MODULES)
        record = _read_manifest(home)
    else:
        # Validate and plan the config edit before touching disk, so a refused
        # config leaves no orphaned plugin/ payload behind.
        _plan(home, command_for)
        _install_conflicts(home)
        with _lock(home):
            plan = _plan(home, command_for)  # re-read under the lock
            _install_conflicts(home)
            record = _read_manifest(home)
            owned, present = _payload_state(home)
            copied = []
            for name in PAYLOAD_MODULES:
                data = (_SCRIPT_DIR / name).read_bytes()
                digest = _digest(data)
                if present.get(name) == digest != owned.get(name):
                    continue  # already there and not recorded as ours: never adopted
                state.write_file(home, plugin / name, data, 0o644)
                copied.append(name)
                owned[name] = digest
                if record is not None:
                    state.write_file(home, _manifest_path(home),
                                     json.dumps(owned, sort_keys=True).encode("utf-8"), 0o600)
            if record is not None and not copied:
                state.write_file(home, _manifest_path(home),
                                 json.dumps(owned, sort_keys=True).encode("utf-8"), 0o600)
            result = _apply(home, command_for, False, plan)
    result.update({"dry_run": dry_run, "copied": copied, "plugin_dir": str(plugin),
                   "manifest_kept": record is None})
    return result


def uninstall(*, dry_run: bool = False, home: Path | None = None) -> dict:
    home = _pin(home)
    plugin = state.plugin_dir(home)
    removal = None
    if dry_run:
        result = _apply(home, lambda e: None, True)
    else:
        # Check the whole tree before taking the lock, so a refusal changes
        # nothing (no lock dir, no config write, no delete).
        _plan(home, lambda e: None)
        with _lock(home):
            plan = _plan(home, lambda e: None)  # re-check under the lock
            result = _apply(home, lambda e: None, False, plan)
            # Only the installed modules whose bytes are still the ones we
            # recorded, by name, through a held folder handle; see
            # state.remove_files. An edited or foreign file stays.
            manifest, present = _payload_state(home)
            ours = [n for n, d in present.items() if d == manifest.get(n)]
            removal = state.remove_files(home, plugin, ours)
            left = {n: d for n, d in manifest.items() if n not in removal["removed"]}
            if manifest:
                state.write_file(home, _manifest_path(home),
                                 json.dumps(left, sort_keys=True).encode("utf-8"), 0o600)
    result.update({"dry_run": dry_run, "plugin_dir": str(plugin), "plugin_removal": removal})
    return result


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Install Token Optimizer's JCode hooks.")
    parser.add_argument("action", choices=("install", "uninstall"))
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--home", type=Path, default=None)
    args = parser.parse_args(argv)
    try:
        if args.action == "install":
            r = install(dry_run=args.dry_run, home=args.home)
        else:
            r = uninstall(dry_run=args.dry_run, home=args.home)
    except RuntimeError as exc:
        print(f"[Token Optimizer] {exc}", file=sys.stderr)
        return 1
    verb = ("Would " if args.dry_run else "") + ("install" if args.action == "install" else "remove")
    print(f"{verb.capitalize()} Token Optimizer JCode hooks: {r['config']}"
          + ("" if r["changed"] else " (already up to date)"))
    if r.get("backup"):
        print(f"  Previous config saved to: {r['backup']}")
    shadowed = [v for v in ENV_OVERRIDES.values() if v in os.environ]
    if shadowed:
        print("  Note: " + ", ".join(shadowed) + " set in this shell override config.toml in jcode.")
    removal = r.get("plugin_removal") or {}
    if removal.get("left_in_place"):
        print(f"  Plugin files left in {r['plugin_dir']}: this platform cannot remove them "
              "without a link race. The hooks are gone; delete the folder by hand if you like.")
    elif removal.get("kept"):
        print(f"  Kept {r['plugin_dir']}: it holds files Token Optimizer did not install or that changed "
              f"since ({', '.join(removal['kept'])}).")
    if r.get("manifest_kept"):
        print(f"  Kept {_manifest_path(_pin(args.home))}: Token Optimizer did not write it, so uninstall "
              "will leave the plugin files in place.")
    if args.action == "install":
        print(f"  Check it: python3 {shlex.quote(str(_SCRIPT_DIR / 'jcode_doctor.py'))}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
