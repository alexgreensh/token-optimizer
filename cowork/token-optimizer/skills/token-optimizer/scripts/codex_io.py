from __future__ import annotations

import json
import os
from pathlib import Path


def _fsync_dir(directory: Path) -> None:
    if os.name != "posix":
        return
    try:
        dfd = os.open(str(directory), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError:
        return
    try:
        os.fsync(dfd)
    except OSError:
        pass
    finally:
        os.close(dfd)


def atomic_write(path: Path, content: str, mode: int = 0o600, *, crlf: bool = False,
                 replace_symlink: bool = False, before_replace=None,
                 durable: bool = True) -> None:
    """Write content to path atomically via tempfile+rename.

    When ``crlf`` is True, ``\\n`` in *content* is converted to ``\\r\\n``
    before writing so that CRLF line endings are preserved through the
    install/uninstall round-trip.

    By default a symlinked *path* is followed and its TARGET is replaced
    (dotfile managers point configs at a master copy and expect that).
    Callers that must replace the symlink ITSELF (never write through it to an
    attacker-chosen target) pass ``replace_symlink=True``.

    When ``durable`` is False, skip ``os.fsync`` on the temp file and parent
    directory (used by hook-path instruction writers that forbid fsync).
    """
    if crlf:
        content = content.replace("\n", "\r\n")
    write_path = path if replace_symlink or not path.is_symlink() else path.resolve(strict=False)
    write_path.parent.mkdir(parents=True, exist_ok=True)
    if replace_symlink and os.name == "posix":
        # Bridge tallies and end markers need exclusive creation in the same
        # directory. Avoid loading tempfile, shutil and the compression codecs.
        # Keep mkstemp's ".<target>." prefix so a leftover names its target.
        tmp_name = str(write_path.with_name(f".{write_path.name}." + os.urandom(12).hex()))
        fd = os.open(tmp_name, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    else:
        import tempfile
        fd, tmp_name = tempfile.mkstemp(prefix=f".{write_path.name}.", dir=str(write_path.parent), text=True)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(content)
            if durable:
                handle.flush()
                try:
                    os.fsync(handle.fileno())
                except OSError:
                    pass
        os.chmod(tmp_name, mode)
        if before_replace is not None and not before_replace():
            raise OSError("configuration changed during write")
        os.replace(tmp_name, write_path)
        if durable:
            _fsync_dir(write_path.parent)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def read_config_text(path: Path) -> tuple[str, bool]:
    """Read a TOML config file, returning ``(text_with_lf, uses_crlf)``.

    The text is decoded as UTF-8 with ``\\r\\n`` normalized to ``\\n`` so
    that downstream regex patterns (which assume LF) work unchanged.
    ``uses_crlf`` is ``True`` when the original file contained ``\\r\\n``,
    so callers can pass it to :func:`atomic_write` to restore CRLF on write.
    Raises ``OSError`` if the file cannot be read.
    """
    raw = path.read_bytes()
    crlf = b"\r\n" in raw
    text = raw.decode("utf-8")
    if crlf:
        text = text.replace("\r\n", "\n")
    return text, crlf


def _parse_config(text):
    try:
        import tomllib
    except ImportError:
        from _measure._vendor import tomli as tomllib
    return tomllib.loads(text)


def read_install_config(path):
    """Only an absent regular path allows starting with an empty config."""
    from config_mutation import _identity
    if path.is_symlink():
        raise ValueError("config.toml must not be a symlink")
    if _identity(path) is None:
        return "", False
    try:
        text, crlf = read_config_text(path)
        _parse_config(text)
    except (OSError, ValueError) as exc:
        raise ValueError("Cannot read config.toml as UTF-8 TOML. Left it untouched.") from exc
    return text, crlf


def check_managed_edit(text, updated, expected, uninstall=False):
    """A marker in a string or an unrelated setting inside a block is not ours."""
    from config_mutation import _same
    before, after = _parse_config(text), _parse_config(updated)
    prompt_key = "experimental_compact_prompt_file"
    if prompt_key in expected:
        old, new = before, after
        old.pop("compact_prompt", None)
        new.pop("compact_prompt", None)
    else:
        old, new = before.setdefault("tui", {}), after.setdefault("tui", {})
        if not isinstance(old, dict) or not isinstance(new, dict):
            raise ValueError("Invalid [tui] configuration")
    for key, value in expected.items():
        old.pop(key, None)
        actual = new.pop(key, None)
        if not uninstall and not _same(actual, value):
            raise ValueError(f"Could not verify {key} in config.toml")
    if prompt_key in expected and not _same(before, after):
        # Older installers put their prompt under the last table (#276).
        # Permit moving only our exact path out of that table.
        def strip_misplaced(table):
            if isinstance(table, list):
                for child in table:
                    strip_misplaced(child)
            elif isinstance(table, dict):
                if table.get(prompt_key) == expected[prompt_key]:
                    table.pop(prompt_key)
                for child in table.values():
                    strip_misplaced(child)

        strip_misplaced(before)
        strip_misplaced(after)
    if not _same(before, after):
        raise ValueError("Refusing to change unrelated config.toml settings")


def edit_install_config(home, edit, expected, *, prepare=None, cleanup=None, uninstall=False):
    """Serialize installer edits with dashboard toggles, including prompt changes."""
    from config_mutation import _identity
    from hook_runtime import current_deadline, lease_lock

    path = ensure_codex_child(home, "config.toml")
    target = home.resolve(strict=True) / path.name
    with lease_lock(home / ".codex-config.lease", deadline=current_deadline(),
                    acquire_timeout=0.05, cohort_throttle=False, reclaim_released=True) as acquired:
        if not acquired:
            raise ValueError("config.toml is busy. Try again.")
        try:
            info = _identity(path)
            text, crlf = read_install_config(path)
        except ValueError:
            if uninstall:
                return "noop"
            raise

        def unchanged():
            return (not path.is_symlink() and path.resolve(strict=False) == target
                    and _identity(path) == info)

        updated, action = edit(text)
        check_managed_edit(text, updated, expected, uninstall)
        if not unchanged():
            raise ValueError("config.toml changed during the edit")
        rollback = prepare() if prepare else None
        try:
            if updated != text:
                import stat
                atomic_write(path, updated, mode=stat.S_IMODE(info[4]) if info else 0o600,
                             crlf=crlf, replace_symlink=True, before_replace=unchanged)
            if path.is_symlink() or path.resolve(strict=False) != target or read_install_config(path)[0] != updated:
                raise ValueError("Could not verify config.toml")
        except (OSError, ValueError):
            # A competing config edit might already reference the new file.
            if rollback and unchanged() and "experimental_compact_prompt_file" not in text:
                rollback()
            raise
        if cleanup and cleanup():
            return "removed"
        return action


def _table_spans(text, loads, header):
    """Locate candidate header lines, including array tables and quoted keys.

    Never trust offsets alone. The caller compares the full parsed result to
    the expected edit, so header-like text in strings cannot redirect a write.
    """
    import re
    headers = list(re.finditer(r"(?m)^[ \t]*\[.*?\][ \t]*(?:#.*)?\r?$", text))
    for index, match in enumerate(headers):
        try:
            if loads(match.group().rstrip("\r")) != header:
                continue
        except ValueError:
            continue
        end = headers[index + 1].start() if index + 1 < len(headers) else len(text)
        yield match.start(), end


def _toggle(text, entry, span, enabled):
    if "enabled" in entry and type(entry["enabled"]) is not bool:
        return False
    if entry.get("enabled", True) is enabled:
        return text
    start, end = span
    block = text[start:end]
    literal = "true" if enabled else "false"
    if "enabled" in entry:
        import re
        pattern = r"""(?m)^([ \t]*(?:enabled|"enabled"|'enabled')[ \t]*=[ \t]*)(?:true|false)(?=[ \t]*(?:#.*)?\r?$)"""
        block, matches = re.subn(pattern, lambda m: m[1] + literal, block)
        if matches != 1:
            return False
    else:
        eol = "\r\n" if "\r\n" in text else "\n"
        if not block.endswith("\n"):
            block += eol
        block += "enabled = " + literal + eol
    entry["enabled"] = enabled
    return text[:start] + block + text[end:]


def toggle_named_table(data, text, loads, prefix, name, enabled):
    group = data.get(prefix)
    entry = group.get(name) if isinstance(group, dict) else None
    if not isinstance(entry, dict) or type(enabled) is not bool:
        return False
    spans = list(_table_spans(text, loads, {prefix: {name: {}}}))
    if len(spans) != 1:
        return False
    return _toggle(text, entry, spans[0], enabled)


def toggle_skill(data, text, loads, target, enabled):
    skills = data.get("skills", {})
    if not isinstance(skills, dict):
        return False
    entries = skills.get("config", [])
    if not isinstance(entries, list):
        return False
    spans = list(_table_spans(text, loads, {"skills": {"config": [{}]}}))
    if len(spans) != len(entries):
        return False
    matches = []
    for entry, span in zip(entries, spans):
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
            return False
        path = Path(entry["path"]).expanduser().resolve(strict=False)
        if path.name != "SKILL.md":
            path = path / "SKILL.md"
        if path == target:
            matches.append((entry, span))
    if len(matches) > 1:
        return False
    if matches:
        return _toggle(text, *matches[0], enabled)
    if enabled:
        return text  # The absence of an override already means enabled.
    data.setdefault("skills", {})["config"] = entries
    entries.append({"path": str(target), "enabled": enabled})
    eol = "\r\n" if "\r\n" in text else "\n"
    suffix = "" if not text or text.endswith("\n") else eol
    return text + suffix + eol.join((
        "", "[[skills.config]]", "path = " + json.dumps(str(target), ensure_ascii=False),
        "enabled = " + ("true" if enabled else "false"), "",
    ))


def atomic_write_json(path: Path, data: object, mode: int = 0o600,
                      replace_symlink: bool = False) -> None:
    """Serialize data as JSON and write to path atomically."""
    atomic_write(path, json.dumps(data, indent=2, sort_keys=False) + "\n", mode=mode,
                 replace_symlink=replace_symlink)


def validate_codex_path(path: Path, home: Path) -> None:
    """Raise ValueError if path or its parent escapes home or is a symlink."""
    if home.exists():
        if home.is_symlink() or not home.is_dir():
            raise ValueError(f"{home} must be a real directory")
        home_resolved = home.resolve(strict=True)
    else:
        home_resolved = home.resolve(strict=False)

    parent = path.parent
    if parent.exists():
        if parent.is_symlink() or not parent.is_dir():
            raise ValueError(f"{parent} must be a real directory")
        if not parent.resolve(strict=True).is_relative_to(home_resolved):
            raise ValueError(f"{parent} escapes Codex home")
    if path.exists():
        if path.is_symlink():
            target_resolved = path.resolve(strict=False)
            user_home = Path.home().resolve(strict=True)
            if not target_resolved.is_relative_to(user_home):
                raise ValueError(f"{path} symlink target escapes user home")
            return
        if not path.resolve(strict=True).is_relative_to(home_resolved):
            raise ValueError(f"{path} escapes Codex home")


def ensure_codex_child(home: Path, *parts: str, create: bool = True) -> Path:
    """Return a path under home, creating missing directories and validating symlinks."""
    if home.exists():
        if home.is_symlink() or not home.is_dir():
            raise ValueError(f"{home} must be a real directory")
    elif create:
        home.mkdir(mode=0o700)
    home_resolved = home.resolve(strict=home.exists())

    target = home.joinpath(*parts)
    parent = target.parent
    if parent.exists():
        if parent.is_symlink() or not parent.is_dir():
            raise ValueError(f"{parent} must be a real directory")
        parent_resolved = parent.resolve(strict=True)
        if not parent_resolved.is_relative_to(home_resolved):
            raise ValueError(f"{parent} escapes Codex home")
    elif create:
        parent.mkdir(mode=0o700)
    if target.exists() and target.is_symlink():
        target_resolved = target.resolve(strict=False)
        user_home = Path.home().resolve(strict=True)
        if not target_resolved.is_relative_to(user_home):
            raise ValueError(f"{target} symlink target escapes user home")
        return target
    target_resolved = target.resolve(strict=target.exists())
    if not target_resolved.is_relative_to(home_resolved):
        raise ValueError(f"{target} escapes Codex home")
    return target
