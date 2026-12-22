#!/usr/bin/env python3
"""Safe, formatting-preserving settings.json editor for TO-owned skillOverrides.

Handles ONLY `~/.claude/settings.json`'s `skillOverrides` map on behalf of
`skill_listing_policy.py`. Designed for zero data loss and exact reversibility:
  - Refuses non-regular files (FIFO/socket/dir), read-only files (no write bits),
    invalid UTF-8, JSON parse errors, non-object roots, and non-object
    `skillOverrides`.
  - Backs up `settings.json` (0600 + fsync) BEFORE every write; refuses to
    mutate if backup fails.
  - Surgically splices ONLY `skillOverrides` spans using stdlib
    `json.JSONDecoder().raw_decode`, keeping every other key and every
    user-owned `skillOverrides` entry byte-for-byte intact.
  - Verifies semantic parity (`json.loads(patched) == target_dict`) before
    writing a single byte.
  - Atomic crash-consistent write: O_EXCL temp -> write -> flush -> fsync ->
    preserve mode -> identity recheck -> os.replace -> dir fsync.

Python 3.9+ stdlib only.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import platform
import re
import stat
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

_VALID_HOST_OVERRIDES = frozenset({"on", "name-only", "user-invocable-only", "off"})
_WS_RE = re.compile(r"[ \t\r\n]*")
MAX_SETTINGS_BYTES = 4 * 1024 * 1024
MAX_BACKUPS = 20


def fsync_dir(directory: Path) -> None:
    """Fsync a directory so renames/unlinks are durable across power loss."""
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    try:
        fd = os.open(str(directory), flags)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _is_regular_file(path: Path) -> bool:
    try:
        st = os.stat(path)
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode)


def file_identity(path: Path) -> Tuple[Any, ...]:
    try:
        st = os.stat(path)
    except OSError:
        return ("absent",)
    return (st.st_mtime_ns, st.st_size, st.st_ino)


def managed_settings_path() -> Path:
    system = platform.system()
    if system == "Windows":
        base = os.environ.get("ProgramData") or "C:\\ProgramData"
        return Path(base) / "ClaudeCode" / "managed-settings.json"
    if system == "Darwin":
        return Path("/Library/Application Support/ClaudeCode/managed-settings.json")
    return Path("/etc/claude-code/managed-settings.json")


def read_external_skill_overrides(
    cwd: Optional[Path] = None,
    *,
    managed_path: Optional[Path] = None,
    extra_paths: Sequence[Optional[Path]] = (),
) -> Tuple[Dict[str, str], Optional[str]]:
    """Read higher-priority settings files fail-closed.

    Returns (overrides_map, unreadable_path_or_None).
    If a higher-priority file exists and is unreadable or invalid JSON, returns
    its path as the second tuple element so callers fail closed.
    """
    project_root = Path(cwd) if cwd is not None else Path.cwd()
    sources: List[Path] = [
        managed_path if managed_path is not None else managed_settings_path(),
        project_root / ".claude" / "settings.json",
        project_root / ".claude" / "settings.local.json",
    ]
    for p in extra_paths:
        if p is not None:
            sources.append(Path(p))

    merged: Dict[str, str] = {}
    for src in sources:
        try:
            if not os.path.lexists(src):
                continue
            if not _is_regular_file(src):
                return merged, str(src)
            raw = src.read_bytes()
            if len(raw) > MAX_SETTINGS_BYTES:
                return merged, str(src)
            data = json.loads(raw.decode("utf-8-sig"))
        except (OSError, UnicodeDecodeError, ValueError, RecursionError):
            return merged, str(src)
        if not isinstance(data, dict):
            return merged, str(src)
        so = data.get("skillOverrides")
        if so is not None:
            if not isinstance(so, dict):
                return merged, str(src)
            for k, v in so.items():
                if isinstance(k, str) and isinstance(v, str) and v in _VALID_HOST_OVERRIDES:
                    merged[k] = v
    return merged, None


def read_settings_checked(
    settings_path: Path,
    *,
    allow_missing: bool = False,
) -> Dict[str, Any]:
    """Read and validate `~/.claude/settings.json` for safe mutation.

    Returns dict with keys:
      ok, exists, dest, raw_text, bom, data, identity, mode, error
    """
    try:
        dest = Path(settings_path).resolve(strict=False)
    except (OSError, RuntimeError, ValueError) as exc:
        return {"ok": False, "exists": False, "dest": Path(settings_path),
                "raw_text": "", "bom": "", "data": {}, "identity": ("absent",),
                "mode": None, "error": f"cannot resolve settings path: {exc}"}

    if not os.path.lexists(dest):
        if allow_missing:
            return {"ok": True, "exists": False, "dest": dest,
                    "raw_text": "{}\n", "bom": "", "data": {},
                    "identity": ("absent",), "mode": None, "error": None}
        return {"ok": False, "exists": False, "dest": dest,
                "raw_text": "", "bom": "", "data": {}, "identity": ("absent",),
                "mode": None, "error": "settings.json is missing"}

    if not _is_regular_file(dest):
        return {"ok": False, "exists": True, "dest": dest,
                "raw_text": "", "bom": "", "data": {}, "identity": ("absent",),
                "mode": None, "error": "settings.json is not a regular file"}

    try:
        st = os.stat(dest)
    except OSError as exc:
        return {"ok": False, "exists": True, "dest": dest,
                "raw_text": "", "bom": "", "data": {}, "identity": ("absent",),
                "mode": None, "error": f"cannot stat settings.json: {exc}"}

    if (st.st_mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH)) == 0:
        return {"ok": False, "exists": True, "dest": dest,
                "raw_text": "", "bom": "", "data": {}, "identity": ("absent",),
                "mode": stat.S_IMODE(st.st_mode),
                "error": "settings.json is read-only (no write bits)"}

    if st.st_size > MAX_SETTINGS_BYTES:
        return {"ok": False, "exists": True, "dest": dest,
                "raw_text": "", "bom": "", "data": {}, "identity": ("absent",),
                "mode": stat.S_IMODE(st.st_mode),
                "error": "settings.json exceeds size limit"}

    try:
        raw_bytes = dest.read_bytes()
    except OSError as exc:
        return {"ok": False, "exists": True, "dest": dest,
                "raw_text": "", "bom": "", "data": {}, "identity": ("absent",),
                "mode": stat.S_IMODE(st.st_mode),
                "error": f"cannot read settings.json: {exc}"}

    bom = ""
    if raw_bytes.startswith(b"\xef\xbb\xbf"):
        bom = "\ufeff"
        raw_bytes = raw_bytes[3:]
    try:
        raw_text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        return {"ok": False, "exists": True, "dest": dest,
                "raw_text": "", "bom": bom, "data": {}, "identity": ("absent",),
                "mode": stat.S_IMODE(st.st_mode),
                "error": f"settings.json is not valid UTF-8: {exc}"}

    try:
        data = json.loads(raw_text)
    except (ValueError, RecursionError) as exc:
        return {"ok": False, "exists": True, "dest": dest,
                "raw_text": raw_text, "bom": bom, "data": {}, "identity": ("absent",),
                "mode": stat.S_IMODE(st.st_mode),
                "error": f"settings.json parse error: {exc}"}

    if not isinstance(data, dict):
        return {"ok": False, "exists": True, "dest": dest,
                "raw_text": raw_text, "bom": bom, "data": {}, "identity": ("absent",),
                "mode": stat.S_IMODE(st.st_mode),
                "error": "settings.json root is not a JSON object"}

    so = data.get("skillOverrides")
    if so is not None and not isinstance(so, dict):
        return {"ok": False, "exists": True, "dest": dest,
                "raw_text": raw_text, "bom": bom, "data": data, "identity": ("absent",),
                "mode": stat.S_IMODE(st.st_mode),
                "error": "settings.json skillOverrides is not a JSON object"}

    return {
        "ok": True,
        "exists": True,
        "dest": dest,
        "raw_text": raw_text,
        "bom": bom,
        "data": data,
        "identity": (st.st_mtime_ns, st.st_size, st.st_ino),
        "mode": stat.S_IMODE(st.st_mode),
        "error": None,
    }


def backup_settings_file(settings_path: Path, backup_dir: Path) -> Optional[Path]:
    """Create a durable 0600 backup copy of `settings_path` before mutation.

    Returns the backup path on success, or None if the backup could not be
    written. Callers MUST refuse to mutate settings.json when this returns None
    for an existing file.
    """
    try:
        dest = Path(settings_path).resolve(strict=False)
        if not os.path.lexists(dest) or not _is_regular_file(dest):
            return None
        raw = dest.read_bytes()
        bdir = Path(backup_dir)
        bdir.mkdir(parents=True, exist_ok=True, mode=0o700)
        if bdir.is_symlink():
            return None
        stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
        target = bdir / f"settings.{stamp}.{os.urandom(4).hex()}.json"
        tmp = bdir / f".bak-{target.name}.{os.getpid()}.writing"
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as fh:
                if hasattr(os, "fchmod"):
                    os.fchmod(fh.fileno(), 0o600)
                fh.write(raw)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(str(tmp), str(target))
            fsync_dir(bdir)
        except BaseException:
            try:
                tmp.unlink()
            except OSError:
                pass
            raise
        _prune_old_backups(bdir, keep=MAX_BACKUPS)
        return target
    except OSError:
        return None


def _prune_old_backups(backup_dir: Path, *, keep: int = MAX_BACKUPS) -> None:
    try:
        entries = sorted(
            (p for p in backup_dir.iterdir()
             if p.is_file() and not p.is_symlink() and p.name.startswith("settings.") and p.name.endswith(".json")),
            key=lambda p: p.name,
            reverse=True,
        )
        for old in entries[keep:]:
            try:
                old.unlink()
            except OSError:
                pass
    except OSError:
        pass


# ------------------------------------------------------------------ Surgical JSON patcher

def _skip_ws(text: str, pos: int) -> int:
    m = _WS_RE.match(text, pos)
    return m.end() if m else pos


def _parse_object_members(
    text: str,
    obj_start: int,
) -> Optional[Tuple[int, List[Dict[str, Any]]]]:
    """Parse direct members of a JSON object starting at `obj_start` (`{`).

    Returns (obj_end_exclusive, members) where each member dict has:
      key, key_start, key_end, colon_pos, val_start, val_end,
      comma_after (index of trailing comma or None).
    """
    dec = json.JSONDecoder()
    n = len(text)
    if obj_start >= n or text[obj_start] != "{":
        return None
    pos = _skip_ws(text, obj_start + 1)
    members: List[Dict[str, Any]] = []
    if pos < n and text[pos] == "}":
        return pos + 1, members

    while pos < n:
        if text[pos] != '"':
            return None
        try:
            key, key_end = dec.raw_decode(text, pos)
        except ValueError:
            return None
        if not isinstance(key, str):
            return None
        cpos = _skip_ws(text, key_end)
        if cpos >= n or text[cpos] != ":":
            return None
        vstart = _skip_ws(text, cpos + 1)
        try:
            _, vend = dec.raw_decode(text, vstart)
        except ValueError:
            return None
        after = _skip_ws(text, vend)
        if after >= n:
            return None
        comma_after: Optional[int] = None
        if text[after] == ",":
            comma_after = after
            members.append({
                "key": key, "key_start": pos, "key_end": key_end,
                "colon_pos": cpos, "val_start": vstart, "val_end": vend,
                "comma_after": comma_after,
            })
            pos = _skip_ws(text, after + 1)
            continue
        if text[after] == "}":
            members.append({
                "key": key, "key_start": pos, "key_end": key_end,
                "colon_pos": cpos, "val_start": vstart, "val_end": vend,
                "comma_after": None,
            })
            return after + 1, members
        return None
    return None


def _detect_eol(text: str) -> str:
    crlf = text.count("\r\n")
    return "\r\n" if crlf > (text.count("\n") - crlf) else "\n"


def _line_indent_at(text: str, pos: int) -> Optional[str]:
    nl = text.rfind("\n", 0, pos)
    if nl == -1:
        return None
    prefix = text[nl + 1:pos]
    if all(ch in (" ", "\t") for ch in prefix):
        return prefix
    return None


def _detect_obj_style(text: str, obj_start: int, obj_end: int, members: Sequence[Mapping[str, Any]],
                      *, fallback_indent: str = "  ", fallback_base: str = "") -> Dict[str, Any]:
    eol = _detect_eol(text)
    multiline = "\n" in text[obj_start:obj_end]
    colon_sep = ": "
    member_indent = fallback_base + fallback_indent
    closing_indent = fallback_base

    if members:
        first = members[0]
        colon_sep = text[first["colon_pos"]:first["val_start"]] or ": "
        ind = _line_indent_at(text, first["key_start"])
        if ind is not None:
            member_indent = ind
            multiline = True
        close_ind = _line_indent_at(text, obj_end - 1)
        if close_ind is not None:
            closing_indent = close_ind
    else:
        close_ind = _line_indent_at(text, obj_end - 1)
        if close_ind is not None:
            closing_indent = close_ind
            member_indent = closing_indent + fallback_indent

    unit = fallback_indent
    if member_indent.startswith(closing_indent) and len(member_indent) > len(closing_indent):
        unit = member_indent[len(closing_indent):]
    elif "\t" in member_indent:
        unit = "\t"
    return {
        "eol": eol,
        "multiline": multiline,
        "colon_sep": colon_sep,
        "member_indent": member_indent,
        "closing_indent": closing_indent,
        "indent_unit": unit,
    }


def _splice_remove_members(
    text: str,
    obj_start: int,
    obj_end: int,
    members: Sequence[Mapping[str, Any]],
    remove_keys: set,
) -> str:
    """Remove specified member keys from a JSON object slice, keeping all others verbatim."""
    kept_indices = [i for i, m in enumerate(members) if m["key"] not in remove_keys]
    if len(kept_indices) == len(members):
        return text
    if not kept_indices:
        # All members removed -> keep `{}` cleanly.
        return text[:obj_start] + "{}" + text[obj_end:]

    # Rebuild ONLY the gaps around removed members; keep every kept member's exact raw slice!
    # When removing trailing entries that were appended at the end, this restores the exact
    # original text byte-for-byte (including trailing whitespace before closing `}`).
    out_parts: List[str] = []
    # Everything up to the first kept member:
    first_kept_idx = kept_indices[0]
    if first_kept_idx == 0:
        out_parts.append(text[:members[0]["key_start"]])
    else:
        # Preserve leading whitespace between `{` and original first member!
        out_parts.append(text[:members[0]["key_start"]])

    for pos_in_kept, idx in enumerate(kept_indices):
        m = members[idx]
        if pos_in_kept > 0:
            prev_idx = kept_indices[pos_in_kept - 1]
            prev_m = members[prev_idx]
            if idx == prev_idx + 1:
                # Adjacent kept members: keep the exact original separator between them!
                out_parts.append(text[prev_m["val_end"]:m["key_start"]])
            else:
                # Non-adjacent: reuse the separator immediately after prev_m (from prev_m val_end to next member start)
                next_orig = members[prev_idx + 1]
                out_parts.append(text[prev_m["val_end"]:next_orig["key_start"]])
        out_parts.append(text[m["key_start"]:m["val_end"]])

    # Closing suffix after the last kept member: preserve original suffix after last member!
    last_orig = members[-1]
    out_parts.append(text[last_orig["val_end"]:])
    return "".join(out_parts)


def _format_entries(entries: Sequence[Tuple[str, str]], *, indent: str, colon_sep: str, eol: str, multiline: bool) -> str:
    if multiline:
        return ("," + eol).join(
            f"{indent}{json.dumps(k, ensure_ascii=False)}{colon_sep}{json.dumps(v, ensure_ascii=False)}"
            for k, v in entries
        )
    return ", ".join(
        f"{json.dumps(k, ensure_ascii=False)}{colon_sep}{json.dumps(v, ensure_ascii=False)}"
        for k, v in entries
    )


def _splice_add_entries(
    text: str,
    obj_start: int,
    obj_end: int,
    members: Sequence[Mapping[str, Any]],
    add_entries: Sequence[Tuple[str, str]],
    *,
    fallback_indent: str = "  ",
    fallback_base: str = "",
) -> str:
    if not add_entries:
        return text
    style = _detect_obj_style(text, obj_start, obj_end, members,
                              fallback_indent=fallback_indent, fallback_base=fallback_base)
    eol = style["eol"]
    multiline = style["multiline"] or (not members and "\n" in text)
    if not members:
        if multiline:
            body = _format_entries(add_entries, indent=style["member_indent"],
                                   colon_sep=style["colon_sep"], eol=eol, multiline=True)
            replacement = "{" + eol + body + eol + style["closing_indent"] + "}"
        else:
            body = _format_entries(add_entries, indent="", colon_sep=style["colon_sep"],
                                   eol=eol, multiline=False)
            replacement = "{" + body + "}"
        return text[:obj_start] + replacement + text[obj_end:]

    last = members[-1]
    if multiline:
        body = _format_entries(add_entries, indent=style["member_indent"],
                               colon_sep=style["colon_sep"], eol=eol, multiline=True)
        insert = "," + eol + body
    else:
        body = _format_entries(add_entries, indent="", colon_sep=style["colon_sep"],
                               eol=eol, multiline=False)
        insert = ", " + body
    return text[:last["val_end"]] + insert + text[last["val_end"]:]


def patch_skill_overrides_text(
    raw_text: str,
    *,
    expected_dict: Mapping[str, Any],
    add_overrides: Mapping[str, str] = (),  # type: ignore[assignment]
    remove_keys: Sequence[str] = (),
    remove_top_level: bool = False,
) -> str:
    """Surgically update ONLY `skillOverrides` in `raw_text`, preserving all other bytes.

    Validates `json.loads(result) == dict(expected_dict)` before returning.
    Falls back to formatting-aware `json.dumps` if the source has exotic layout
    and re-validates parity before returning.
    """
    add_map = dict(add_overrides) if add_overrides else {}
    rem_set = set(remove_keys)
    patched = _try_surgical_patch(
        raw_text,
        add_map=add_map,
        rem_set=rem_set,
        remove_top_level=remove_top_level,
    )
    if patched is not None:
        try:
            if json.loads(patched) == dict(expected_dict):
                return patched
        except ValueError:
            pass

    # Safe formatting-aware fallback (still preserves detected indent, EOL, trailing newline).
    eol = _detect_eol(raw_text)
    root_start = _skip_ws(raw_text, 0)
    parsed_root = _parse_object_members(raw_text, root_start)
    indent_arg: Any = 2
    if parsed_root is not None:
        root_end, root_members = parsed_root
        rstyle = _detect_obj_style(raw_text, root_start, root_end, root_members)
        if not rstyle["multiline"]:
            indent_arg = None
        else:
            unit = rstyle["indent_unit"]
            indent_arg = unit if unit == "\t" else (len(unit) if unit and set(unit) == {" "} else 2)
    trailing_nl = raw_text.endswith(("\n", "\r\n"))
    dumped = json.dumps(dict(expected_dict), indent=indent_arg, ensure_ascii=False)
    if eol != "\n":
        dumped = dumped.replace("\n", eol)
    if trailing_nl:
        dumped += eol
    if json.loads(dumped) != dict(expected_dict):
        raise ValueError("patched settings failed semantic parity verification")
    return dumped


def _try_surgical_patch(
    raw_text: str,
    *,
    add_map: Dict[str, str],
    rem_set: set,
    remove_top_level: bool,
) -> Optional[str]:
    root_start = _skip_ws(raw_text, 0)
    parsed_root = _parse_object_members(raw_text, root_start)
    if parsed_root is None:
        return None
    root_end, root_members = parsed_root
    rstyle = _detect_obj_style(raw_text, root_start, root_end, root_members)
    so_member = next((m for m in root_members if m["key"] == "skillOverrides"), None)

    if so_member is None:
        if remove_top_level or not add_map:
            return raw_text
        # Insert new top-level `"skillOverrides": { ... }` before root closing `}`.
        eol = rstyle["eol"]
        multiline = rstyle["multiline"] or (not root_members and "\n" in raw_text)
        entries = sorted(add_map.items())
        if multiline:
            inner_indent = rstyle["member_indent"] + rstyle["indent_unit"]
            inner_body = _format_entries(entries, indent=inner_indent,
                                         colon_sep=rstyle["colon_sep"], eol=eol, multiline=True)
            so_val = "{" + eol + inner_body + eol + rstyle["member_indent"] + "}"
            prop = f'{rstyle["member_indent"]}"skillOverrides"{rstyle["colon_sep"]}{so_val}'
            if not root_members:
                return raw_text[:root_start] + "{" + eol + prop + eol + rstyle["closing_indent"] + "}" + raw_text[root_end:]
            last = root_members[-1]
            return raw_text[:last["val_end"]] + "," + eol + prop + raw_text[last["val_end"]:]
        inner_body = _format_entries(entries, indent="", colon_sep=rstyle["colon_sep"],
                                     eol=eol, multiline=False)
        prop = f'"skillOverrides"{rstyle["colon_sep"]}{{{inner_body}}}'
        if not root_members:
            return raw_text[:root_start] + "{" + prop + "}" + raw_text[root_end:]
        last = root_members[-1]
        return raw_text[:last["val_end"]] + ", " + prop + raw_text[last["val_end"]:]

    if remove_top_level:
        return _splice_remove_members(raw_text, root_start, root_end, root_members, {"skillOverrides"})

    so_start = so_member["val_start"]
    parsed_so = _parse_object_members(raw_text, so_start)
    if parsed_so is None:
        return None
    so_end, so_members = parsed_so

    text = raw_text
    if rem_set:
        text = _splice_remove_members(text, so_start, so_end, so_members, rem_set)
        # Re-parse updated skillOverrides span before adding entries.
        parsed_root2 = _parse_object_members(text, _skip_ws(text, 0))
        if parsed_root2 is None:
            return None
        so_member2 = next((m for m in parsed_root2[1] if m["key"] == "skillOverrides"), None)
        if so_member2 is None:
            return None
        parsed_so2 = _parse_object_members(text, so_member2["val_start"])
        if parsed_so2 is None:
            return None
        so_start = so_member2["val_start"]
        so_end, so_members = parsed_so2

    if add_map:
        existing_keys = {m["key"] for m in so_members}
        to_add = [(k, v) for k, v in sorted(add_map.items()) if k not in existing_keys]
        if to_add:
            text = _splice_add_entries(
                text, so_start, so_end, so_members, to_add,
                fallback_indent=rstyle["indent_unit"],
                fallback_base=rstyle["member_indent"],
            )
    return text


def atomic_write_settings_text(
    settings_path: Path,
    text: str,
    *,
    bom: str = "",
    expected_identity: Optional[Tuple[Any, ...]] = None,
    dest_mode: Optional[int] = None,
    target_dict: Optional[Mapping[str, Any]] = None,
    guard_fn: Optional[Callable[[Dict[str, Any], Optional[set], Path], Tuple[bool, str]]] = None,
    allow_removing_keys: Optional[set] = None,
) -> Tuple[bool, Optional[str]]:
    """Crash-consistent atomic write of settings.json text.

    Steps:
      1. Validate JSON parses cleanly and matches `target_dict` (if supplied).
      2. Run `guard_fn` choke point (if supplied).
      3. Create O_EXCL temp file in `dest.parent`, write UTF-8 bytes, flush, fsync.
      4. Preserve original permissions (`dest_mode`).
      5. Re-check `expected_identity` right before `os.replace`.
      6. `os.replace(tmp, dest)` + `fsync_dir(dest.parent)`.
    """
    try:
        parsed = json.loads(text)
    except ValueError as exc:
        return False, f"refusing to write invalid JSON: {exc}"
    if not isinstance(parsed, dict):
        return False, "refusing to write non-object settings"
    if target_dict is not None and parsed != dict(target_dict):
        return False, "patched settings text did not match target dict"

    try:
        dest = Path(settings_path).resolve(strict=False)
    except (OSError, RuntimeError, ValueError) as exc:
        return False, f"cannot resolve settings path: {exc}"

    if guard_fn is not None:
        ok, why = guard_fn(parsed, allow_removing_keys, dest)
        if not ok:
            return False, why

    dest.parent.mkdir(parents=True, exist_ok=True)
    raw = (bom + text).encode("utf-8")
    tmp = dest.parent / f".settings-slp-{os.getpid()}-{os.urandom(6).hex()}.writing"
    tmp_active = False
    try:
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        tmp_active = True
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        if dest_mode is None and os.name != "nt":
            try:
                um = os.umask(0)
                os.umask(um)
                dest_mode = 0o666 & ~um
            except OSError:
                dest_mode = None
        if dest_mode is not None:
            try:
                os.chmod(str(tmp), dest_mode)
            except OSError:
                pass
        if expected_identity is not None and (
            file_identity(dest) != expected_identity
            or Path(settings_path).resolve(strict=False) != dest
        ):
            return False, "settings.json changed concurrently before replace"
        os.replace(str(tmp), str(dest))
        tmp_active = False
        fsync_dir(dest.parent)
        return True, None
    except OSError as exc:
        return False, f"settings.json write failed ({type(exc).__name__}: {exc})"
    finally:
        if tmp_active:
            try:
                tmp.unlink()
            except OSError:
                pass
