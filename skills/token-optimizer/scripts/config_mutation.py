"""Checked, single-lease edits for user settings and Codex configuration.

Approval and undo callers can use move_mcp(facade, action, name,
expected_path=resolved_path, expected_sha256=file_digest, expected_server=entry).
The digest covers the original file bytes, including whitespace and BOM.
"""
from __future__ import annotations

import hashlib
import json
import stat
from pathlib import Path


def _unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate settings key")
    return obj


def _same(left, right):
    # True == 1 in Python. An unrelated type change is still a lost setting.
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(_same(v, right[k]) for k, v in left.items())
    if isinstance(left, list):
        return len(left) == len(right) and all(_same(a, b) for a, b in zip(left, right))
    return left == right


def _identity(path):
    try:
        info = path.stat()
    except FileNotFoundError:
        if path.is_symlink():
            raise ValueError("dangling configuration symlink")
        return None
    if not stat.S_ISREG(info.st_mode) or not info.st_mode & 0o222:
        raise ValueError("configuration is not a writable regular file")
    # File reads may change atime. Keep only stable identity and edit signals.
    return (info.st_mtime_ns, info.st_size, info.st_ino, info.st_dev, info.st_mode, info.st_ctime_ns)


def _dashboard_binding(runtime, path, digest, action, name):
    payload = json.dumps([runtime, str(path), digest, action, name])
    return hashlib.sha256(payload.encode()).hexdigest()


def dashboard_snapshot(facade, runtime):
    """Render rows and opaque approvals from the same bytes, bypassing mtime caches."""
    codex = runtime == "codex"
    source = facade._codex_config_path() if codex else facade.SETTINGS_PATH
    try:
        path = source.resolve(strict=True)
        if not path.is_file():
            raise ValueError("expected a regular file")
        raw = path.read_bytes()
        data = (facade.tomllib.loads(raw.decode()) if codex else
                json.loads(raw, object_pairs_hook=_unique_object))
        if not isinstance(data, dict) or source.resolve(strict=True) != path:
            raise ValueError("cannot bind dashboard inventory")
    except (OSError, ValueError, RuntimeError, AttributeError):
        return {}, lambda action, name: ""
    digest = hashlib.sha256(raw).hexdigest()
    return data, lambda action, name: _dashboard_binding(runtime, path, digest, action, name)


def dashboard_mcp(facade, action, name, binding):
    manager = facade._manage_codex_mcp if facade.detect_runtime() == "codex" else facade._manage_mcp
    ok = manager(action, name, approval=(action, name, binding))
    message = f"{action.capitalize()}d MCP server: {name}" if ok else (
        f"Could not {action} {name}. Refresh the dashboard and review the current server.")
    return ok, message


def mutate_config(facade, runtime, edit, *, expected_path=None, expected_sha256=None, approval=None,
                  allow_missing=False, allow_removing_keys=(), user_initiated=True,
                  settings_replaced=None):
    """Call edit(data, text) under the runtime lease, returning verified success.

    Mutate the parsed object in place. Return True for Claude, the edited
    source text for Codex (it must parse to exactly that object), or False to
    refuse. Do not perform another settings write inside the callback. Pass
    the absolute resolved path and raw SHA-256 from preview for approved work.
    Only an explicit Codex skill edit may opt into creating a missing file.
    Unknown state, contention, drift or failed readback returns False.
    For Claude, settings_replaced records a successful replacement independently
    of verification. A later edit can make readback fail even after a real write.
    """
    if runtime not in ("claude", "codex") or not callable(edit):
        return False
    codex = runtime == "codex"
    try:
        source = facade._codex_config_path() if codex else facade.SETTINGS_PATH
        dest = source.resolve(strict=False)
        lock = (facade._codex_config_lock() if codex else
                facade._settings_lock(user_initiated=user_initiated))
        with lock as acquired:
            if not acquired or facade.detect_runtime() != runtime:
                return False
            path = facade._safe_codex_config_path() if codex else facade.SETTINGS_PATH
            if path.resolve(strict=False) != dest:
                return False
            if expected_path is not None and dest != Path(expected_path):
                return False
            info = _identity(path)
            if info is None and (not codex or not allow_missing or expected_sha256 is not None):
                return False
            raw = path.read_bytes() if info is not None else b""
            if approval is not None:
                action, name, binding = approval
                if binding != _dashboard_binding(runtime, dest, hashlib.sha256(raw).hexdigest(), action, name):
                    return False
            if expected_sha256 is not None and hashlib.sha256(raw).hexdigest() != expected_sha256:
                return False

            def unchanged():
                return (path.resolve(strict=False) == dest and _identity(path) == info
                        and (not codex or not path.is_symlink()))

            def parse(text):
                if codex:
                    return facade.tomllib.loads(text)
                return json.loads(text, object_pairs_hook=_unique_object)

            encoding = "utf-8" if codex else "utf-8-sig"
            text = raw.decode(encoding)
            data = parse(text) if info is not None else {}
            if not isinstance(data, dict) or not unchanged():
                return False
            result = edit(data, text)
            if codex:
                if not isinstance(result, str) or not _same(parse(result), data):
                    return False
                if not unchanged():
                    return False
                if info is None and result == text:
                    return True  # Enabling an implicit skill needs no config file.
                if result != text:
                    facade.codex_io.atomic_write(
                        path, result, mode=stat.S_IMODE(info[4]) if info else 0o600,
                        replace_symlink=True, before_replace=unchanged)
                    facade._codex_config_cache = None
            else:
                if result is not True or not _same(parse(json.dumps(data, allow_nan=False)), data):
                    return False
                if not unchanged():
                    return False
                if not facade._write_settings_atomic_locked(
                        data, allow_removing_keys, _report_refusal=False, expect_identity=info[:3], expect_path=dest):
                    return False
                if settings_replaced is not None:
                    settings_replaced()
            if path.resolve(strict=False) != dest or (codex and path.is_symlink()):
                return False
            saved = path.read_bytes().decode(encoding)
            return (not codex or saved == result) and _same(parse(saved), data)
    except (OSError, ValueError, TypeError, RuntimeError, OverflowError):
        return False


def merge_server_edits(base, mine, fresh, merged):
    """Keep unrelated additions in both server maps for older snapshot callers."""
    absent = object()
    for key in ("mcpServers", "_disabledMcpServers"):
        old, requested, current = (row.get(key, {}) for row in (base, mine, fresh))
        if _same(base.get(key, absent), mine.get(key, absent)) or _same(old, current):
            continue
        if not all(isinstance(group, dict) for group in (old, requested, current)):
            raise ValueError("MCP server map changed type")
        result = dict(current)
        for name in old.keys() | requested.keys():
            original = old.get(name, absent)
            if _same(original, requested.get(name, absent)):
                continue
            if not _same(original, current.get(name, absent)):
                raise ValueError("MCP entry changed since settings were read")
            if name in requested:
                result[name] = requested[name]
            else:
                result.pop(name)
        if result or key in mine:
            merged[key] = result
        else:
            merged.pop(key, None)


def move_mcp(facade, action, name, *, expected_path=None, expected_sha256=None,
             expected_server=None, approval=None, settings_replaced=None, keep_disabled_map=False):
    """Move exactly one Claude entry. Never replace a destination, even on undo."""
    if action not in ("enable", "disable") or not isinstance(name, str) or not name:
        return False
    active, disabled = "mcpServers", "_disabledMcpServers"
    src, dst = (active, disabled) if action == "disable" else (disabled, active)
    if expected_server is None:
        # CLI actions pin the chosen entry now. Dashboard edits also check the
        # displayed snapshot under the lease.
        try:
            target = facade.SETTINGS_PATH.resolve(strict=True)
            if expected_path is not None and target != Path(expected_path):
                return False
            if _identity(target) is None:
                return False
            data = json.loads(target.read_bytes(), object_pairs_hook=_unique_object)
            expected_server = data[src][name]
            expected_path = target
        except (OSError, ValueError, TypeError, KeyError, RuntimeError):
            return False
    if not isinstance(expected_server, dict):
        return False

    def move(data, text):
        source, target = data.get(src), data.get(dst, {})
        if not isinstance(source, dict) or not isinstance(target, dict) or name in target:
            return False
        entry = source.get(name)
        if not _same(entry, expected_server):
            return False
        target[name] = source.pop(name)
        data[dst] = target
        if src == disabled and not source and not keep_disabled_map:
            del data[src]
        return True

    return mutate_config(facade, "claude", move, expected_path=expected_path, approval=approval,
                         expected_sha256=expected_sha256, settings_replaced=settings_replaced,
                         allow_removing_keys={disabled} if src == disabled and not keep_disabled_map else ())
