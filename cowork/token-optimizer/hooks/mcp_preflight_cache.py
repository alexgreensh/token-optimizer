"""Stat-validated cache stamp for hooks/mcp-preflight.sh.

Written ONLY by hooks/run.py after real Python json.loads() evaluation of host
disablement, Cowork stand-down, and enterprise consent. Never parses or trusts
unvalidated files; any stat change (dev/ino/size/mtime_ns/ctime_ns) invalidates
the stamp immediately so hooks/mcp-preflight.sh falls back to Python.
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path


def _posix_cksum(data: bytes) -> str:
    crc = 0
    for b in data:
        crc ^= b << 24
        for _ in range(8):
            crc = ((crc << 1) ^ 0x04C11DB7) & 0xFFFFFFFF if (crc & 0x80000000) else (crc << 1) & 0xFFFFFFFF
    n = len(data)
    while n:
        crc ^= (n & 0xFF) << 24
        for _ in range(8):
            crc = ((crc << 1) ^ 0x04C11DB7) & 0xFFFFFFFF if (crc & 0x80000000) else (crc << 1) & 0xFFFFFFFF
        n >>= 8
    return f"{(~crc) & 0xFFFFFFFF}-{len(data)}"


def _stat_token(path: Path) -> str:
    try:
        if path.is_symlink() or not path.is_file():
            return "absent"
        st = path.stat()
    except OSError:
        return "absent"
    m_s, m_ns = divmod(st.st_mtime_ns, 1_000_000_000)
    c_s, c_ns = divmod(st.st_ctime_ns, 1_000_000_000)
    return f"{st.st_dev}:{st.st_ino}:{st.st_size}:{m_s}.{m_ns:09d}:{c_s}.{c_ns:09d}"


def _claude_dir() -> Path | None:
    raw = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    if raw:
        if raw.startswith("~"):
            return None
        cand = Path(raw)
        try:
            if cand.is_absolute() and cand.is_dir() and not cand.is_symlink():
                return cand
        except OSError:
            return None
    home = os.environ.get("HOME", "").strip()
    if not home or not home.startswith("/"):
        return None
    return Path(home.rstrip("/")) / ".claude"


def _cache_dir() -> Path | None:
    if sys.platform not in ("darwin", "linux"):
        return None
    raw = os.environ.get("XDG_CACHE_HOME", "").strip()
    if raw and raw.startswith("/"):
        base = Path(raw.rstrip("/"))
    else:
        home = os.environ.get("HOME", "").strip()
        if not home or not home.startswith("/"):
            return None
        base = Path(home.rstrip("/")) / ".cache"
    return base / "token-optimizer" / "mcp-preflight"


def _eligible_env() -> bool:
    if sys.platform not in ("darwin", "linux"):
        return False
    rt = os.environ.get("TOKEN_OPTIMIZER_RUNTIME", "").strip().lower()
    if rt not in ("", "claude"):
        return False
    if os.environ.get("CLAUDE_PLUGIN_DATA", "").strip():
        return False
    if os.environ.get("CODEX_HOME", "").strip():
        return False
    return True


def _stamp_path(root: Path, claude_dir: Path) -> Path | None:
    cdir = _cache_dir()
    if cdir is None:
        return None
    key_bytes = f"{str(root).rstrip('/')}\n{str(claude_dir).rstrip('/')}".encode("utf-8")
    return cdir / f"allow-v1-{_posix_cksum(key_bytes)}.stamp"


def _remote_flag() -> str:
    if os.environ.get("CLAUDE_CODE_REMOTE", "").strip().lower() in ("1", "true", "yes", "on"):
        return "1"
    if os.environ.get("CLAUDE_CODE_CONTAINER_ID", "").strip():
        return "1"
    return "0"


def clear_allow(plugin_root: Path) -> None:
    """Remove any cached allow stamp for this (plugin_root, claude_dir). Never raises."""
    try:
        claude_dir = _claude_dir()
        if claude_dir is None:
            return
        stamp = _stamp_path(plugin_root, claude_dir)
        if stamp is not None and stamp.exists() and not stamp.is_symlink():
            stamp.unlink()
    except OSError:
        pass


def record_allow(plugin_root: Path) -> None:
    """Atomically write the stat-validated allow stamp. Never raises."""
    try:
        if not _eligible_env():
            return
        claude_dir = _claude_dir()
        if claude_dir is None:
            return
        stamp = _stamp_path(plugin_root, claude_dir)
        if stamp is None:
            return
        cdir = stamp.parent
        cdir.mkdir(parents=True, exist_ok=True, mode=0o700)
        if cdir.is_symlink() or os.stat(cdir).st_uid != os.geteuid():
            return
        root_str = str(plugin_root).rstrip("/")
        line = "\t".join((
            "ALLOW",
            root_str,
            _stat_token(claude_dir / "settings.json"),
            _stat_token(claude_dir / "token-optimizer" / "config.json"),
            _stat_token(plugin_root / ".claude-plugin" / "plugin.json"),
            _stat_token(plugin_root / ".claude-plugin" / "marketplace.json"),
            _remote_flag(),
        )) + "\n"
        fd, tmp = tempfile.mkstemp(dir=str(cdir), prefix=".allow-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(line)
            os.chmod(tmp, 0o600)
            os.replace(tmp, str(stamp))
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
    except Exception:
        pass
