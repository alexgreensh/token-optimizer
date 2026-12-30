"""Lean PreToolUse Read decision router (Speed Step 7).

Handles the fast-path first-read and unconfirmed-read cases without importing
the 2,177-line ``read_cache.py`` or 2,856-line ``structure_map.py`` while
preserving 100% of access policy (``.contextignore``), binary warnings,
big-noncode-read, first-read compression, codemap tracking, confirmed-reread
substitutions, and decision logging.

Any case that could deny, substitute, warn, or apply access policy delegates
immediately to ``read_cache`` with the already-read stdin payload shared.
Python 3.9 compatible.
"""
from __future__ import annotations

import json
import os
import stat as stat_module
import time
from pathlib import Path

import hook_state_markers

_BINARY_EXTS = frozenset({
    ".pdf", ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".ico", ".svg",
    ".tif", ".tiff", ".heic", ".avif", ".mp3", ".mp4", ".wav", ".mov", ".avi",
    ".mkv", ".zip", ".tar", ".gz", ".bz2", ".xz", ".7z", ".rar", ".whl", ".jar",
    ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".odt", ".ods", ".odp",
    ".woff", ".woff2", ".ttf", ".otf", ".eot", ".pyc", ".pyo", ".so", ".dylib",
    ".dll", ".exe", ".bin", ".db", ".sqlite", ".sqlite3", ".parquet", ".arrow",
})
# Keep well under both big_noncode_read (50 KB) and first_read_compress thresholds.
_FAST_MAX_FILE_BYTES = 16_384


def _snapshot_dir() -> Path:
    return hook_state_markers.fast_snapshot_dir()


def _has_contextignore(file_path: str) -> bool:
    """True if global runtime .contextignore or any ancestor directory holds .contextignore.

    Matches read_cache._load_contextignore_patterns() (which loads both project
    Path('.contextignore') and runtime_home() / '.contextignore') plus ancestor
    directories so access policy is never bypassed on the fast path.
    """
    try:
        global_ignore = hook_state_markers.fast_runtime_home() / ".contextignore"
        if global_ignore.exists():
            return True
    except OSError:
        return True  # fail-safe: delegate to read_cache
    checked = set()
    for start in (os.path.dirname(file_path), os.getcwd()):
        cur = os.path.realpath(start) if start else ""
        for _ in range(32):
            if not cur or cur in checked:
                break
            checked.add(cur)
            if os.path.exists(os.path.join(cur, ".contextignore")):
                return True
            parent = os.path.dirname(cur)
            if parent == cur:
                break
            cur = parent
    return False


def _read_cache_disabled() -> bool:
    raw = os.environ.get("TOKEN_OPTIMIZER_READ_CACHE", "").strip().lower()
    if raw in ("0", "false", "no", "off"):
        return True
    try:
        cfg_p = hook_state_markers.fast_runtime_home() / "token-optimizer" / "config.json"
        if cfg_p.is_file():
            with open(cfg_p, "rb") as fh:
                cfg = json.loads(fh.read().decode("utf-8", errors="replace"))
            if isinstance(cfg, dict) and cfg.get("read_cache_enabled") is False:
                return True
    except (OSError, ValueError):
        pass
    return False


def _pending_ticket(tool_id: str, offset: int, limit: int, st: os.stat_result) -> str:
    ver = [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns]
    return json.dumps([tool_id, offset, limit, ver], separators=(",", ":"))


def _delegate_to_read_cache(payload: dict[str, Any], script_args: list[str]) -> int:
    import sys
    import hook_io
    hook_io.read_stdin_hook_input = lambda *_a, **_k: dict(payload)
    sys.argv = ["read_cache", *script_args]
    import read_cache
    if hasattr(read_cache, "read_stdin_hook_input"):
        read_cache.read_stdin_hook_input = hook_io.read_stdin_hook_input
    read_cache.main()
    return 0


_INIT_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS file_reads (
    file_path TEXT PRIMARY KEY, mtime_ns INTEGER NOT NULL, size_bytes INTEGER NOT NULL,
    ranges_seen TEXT NOT NULL DEFAULT '[]', tokens_est INTEGER NOT NULL DEFAULT 0,
    read_count INTEGER NOT NULL DEFAULT 1, content_hash TEXT, last_access REAL NOT NULL,
    last_replacement_fingerprint TEXT DEFAULT '', last_replacement_type TEXT DEFAULT '',
    repeat_replacement_count INTEGER DEFAULT 0, last_structure_reason TEXT DEFAULT '',
    last_structure_confidence REAL DEFAULT 0.0, last_tool_use_id TEXT DEFAULT '',
    delta_debit_tokens INTEGER NOT NULL DEFAULT 0, consecutive_denials INTEGER NOT NULL DEFAULT 0,
    pending_read TEXT DEFAULT '', recovery TEXT DEFAULT '', recovery_id TEXT DEFAULT '',
    revision TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_file_reads_last_access ON file_reads(last_access DESC);
CREATE TABLE IF NOT EXISTS tool_outputs (
    tool_use_id TEXT PRIMARY KEY, tool_name TEXT NOT NULL, tool_type TEXT NOT NULL,
    command_or_path TEXT, output_hash TEXT NOT NULL, output_chars INTEGER NOT NULL,
    output_tokens_est INTEGER NOT NULL, compressed_preview TEXT, timestamp REAL NOT NULL,
    source_file_path TEXT, language TEXT, archived_from TEXT, output_text TEXT,
    truncated INTEGER, index_truncated INTEGER
);
CREATE TABLE IF NOT EXISTS command_outputs (
    command_hash TEXT PRIMARY KEY, command_text TEXT NOT NULL, output_hash TEXT NOT NULL,
    output_chars INTEGER NOT NULL, compressed_output TEXT, timestamp REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS command_run_streaks (
    command_hash TEXT PRIMARY KEY, command_text TEXT NOT NULL, output_hash TEXT NOT NULL,
    streak INTEGER NOT NULL, nudged_streak INTEGER, last_ts REAL NOT NULL,
    fail_streak INTEGER NOT NULL DEFAULT 0, fail_nudged_streak INTEGER,
    inline_run_count INTEGER NOT NULL DEFAULT 0, inline_nudged_count INTEGER
);
CREATE TABLE IF NOT EXISTS cached_content (
    file_path TEXT PRIMARY KEY, content TEXT NOT NULL, content_hash TEXT NOT NULL,
    cached_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS session_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS context_intel_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, tool_name TEXT NOT NULL, tool_use_id TEXT NOT NULL,
    summary TEXT NOT NULL, output_chars INTEGER NOT NULL, timestamp REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_intel_timestamp ON context_intel_events(timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_intel_tool_use ON context_intel_events(tool_use_id);
CREATE TABLE IF NOT EXISTS activity_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT, tool_name TEXT NOT NULL, tool_bucket TEXT NOT NULL,
    has_error INTEGER NOT NULL DEFAULT 0, timestamp REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS hint_serves (
    file_path TEXT PRIMARY KEY, served_at REAL NOT NULL, credited INTEGER NOT NULL DEFAULT 0
);
"""


def _fast_create_db_and_insert(
    db_path: Path,
    file_path: str,
    st: os.stat_result,
    now: float,
    tool_use_id: str,
    ticket: str,
    tpath: Any,
    marker_gen: int,
    ctx_gen: int = 0,
) -> bool:
    import sqlite3
    try:
        db_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        conn = sqlite3.connect(str(db_path), timeout=0.05)
        try:
            conn.execute("PRAGMA busy_timeout=50")
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.executescript(_INIT_SCHEMA_SQL)
            conn.execute("BEGIN IMMEDIATE")
            if marker_gen > 0:
                conn.execute(
                    "INSERT OR REPLACE INTO session_meta (key, value) VALUES ('marker_reset_applied', ?)",
                    (str(marker_gen),),
                )
                conn.execute(
                    "INSERT OR REPLACE INTO session_meta (key, value) VALUES ('reset_epoch', ?)",
                    (str(marker_gen),),
                )
            if ctx_gen > 0:
                conn.execute(
                    "INSERT OR REPLACE INTO session_meta (key, value) VALUES ('marker_context_reset_applied', ?)",
                    (str(ctx_gen),),
                )
            if tpath and isinstance(tpath, str):
                try:
                    tsize = os.stat(tpath).st_size
                    conn.execute(
                        "INSERT OR REPLACE INTO session_meta (key, value) VALUES ('compact_scan_cursor', ?)",
                        (json.dumps({"v": 2, "paths": {tpath: tsize}, "seen": []}),),
                    )
                except OSError:
                    pass
            conn.execute(
                "INSERT OR REPLACE INTO file_reads "
                "(file_path, mtime_ns, size_bytes, ranges_seen, tokens_est, read_count, "
                "content_hash, last_access, last_tool_use_id, pending_read, revision) "
                "VALUES (?, ?, ?, '[]', 0, 1, NULL, ?, ?, ?, ?)",
                (file_path, st.st_mtime_ns, st.st_size, now, tool_use_id, ticket, os.urandom(16).hex()),
            )
            conn.commit()
            try:
                os.chmod(db_path, 0o600)
            except OSError:
                pass
            return True
        finally:
            conn.close()
    except (sqlite3.Error, OSError):
        return False


def handle_pretool_read(script_args: list[str]) -> int:
    """Fast path for ``read_cache.py --quiet`` PreToolUse Read."""
    payload = hook_state_markers.read_stdin_json(65536)
    if not payload:
        return 0
    if payload.get("tool_name") != "Read":
        return 0
    if _read_cache_disabled():
        return 0

    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        return 0
    raw_path = tool_input.get("file_path", "")
    if not raw_path or not isinstance(raw_path, str):
        return 0
    try:
        offset = int(tool_input.get("offset") or 0)
        limit = int(tool_input.get("limit") or 0)
    except (TypeError, ValueError):
        return 0
    if offset < 0 or limit < 0:
        return 0

    file_path = os.path.realpath(raw_path)
    # Access policy (.contextignore) MUST run before any fast exit.
    if _has_contextignore(file_path):
        return _delegate_to_read_cache(payload, script_args)

    _, ext = os.path.splitext(file_path)
    if ext.lower() in _BINARY_EXTS:
        return _delegate_to_read_cache(payload, script_args)

    # Its ticket would replace the one of a Read the model itself still has running.
    if hook_state_markers.is_script_call(payload):
        return 0

    if os.environ.get("TOKEN_OPTIMIZER_COVERAGE_FUNNEL", "").strip() == "1":
        return _delegate_to_read_cache(payload, script_args)

    snap = _snapshot_dir()
    if (snap / "read-savings-pending").is_dir():
        return _delegate_to_read_cache(payload, script_args)
    if (snap / "codemap").is_dir():
        return _delegate_to_read_cache(payload, script_args)

    try:
        st = os.stat(file_path)
    except OSError:
        return _delegate_to_read_cache(payload, script_args)
    if not stat_module.S_ISREG(st.st_mode) or st.st_size > _FAST_MAX_FILE_BYTES:
        return _delegate_to_read_cache(payload, script_args)

    session_id = str(payload.get("agent_id") or payload.get("session_id") or "unknown")
    ledgers = snap / "postcompact-reread"
    if ledgers.is_dir():
        import hashlib
        # Same name as postcompact_reread.state_path_for: this session may get steered.
        if (ledgers / (hashlib.sha256(session_id.encode("utf-8", "surrogatepass")).hexdigest() + ".json")).is_file():
            return _delegate_to_read_cache(payload, script_args)
    safe_sid = hook_state_markers._safe_sid(session_id) or "unknown"
    db_path = snap / "session-store" / f"{safe_sid}.db"
    marker_state = hook_state_markers.read_reset_state(snap, safe_sid)
    try:
        marker_gen = max(0, int(marker_state.get("gen", 0)))
    except (TypeError, ValueError):
        marker_gen = 0
    try:
        ctx_gen = max(0, int(marker_state.get("context_gen", 0)))
    except (TypeError, ValueError):
        ctx_gen = 0

    # Single short transaction for read-check-update when DB exists (avoids
    # opening separate ro + rw SQLite connections and validates revision).
    tool_use_id = str(payload.get("tool_use_id") or "")
    ticket = _pending_ticket(tool_use_id, offset, limit, st)
    now = time.time()
    db_existed = db_path.is_file()
    if db_existed:
        import sqlite3
        try:
            conn = sqlite3.connect(str(db_path), timeout=0.05)
            try:
                conn.execute("PRAGMA busy_timeout=50")
                conn.execute("BEGIN IMMEDIATE")
                applied_r = conn.execute(
                    "SELECT value FROM session_meta WHERE key = 'marker_reset_applied'"
                ).fetchone()
                applied = int(applied_r[0]) if applied_r and applied_r[0] else 0
                applied_ctx_r = conn.execute(
                    "SELECT value FROM session_meta WHERE key = 'marker_context_reset_applied'"
                ).fetchone()
                applied_ctx = int(applied_ctx_r[0]) if applied_ctx_r and applied_ctx_r[0] else 0
                if marker_gen <= applied and ctx_gen <= applied_ctx:
                    existing_row = conn.execute(
                        "SELECT ranges_seen, pending_read, recovery, delta_debit_tokens, "
                        "last_tool_use_id, mtime_ns, size_bytes, revision "
                        "FROM file_reads WHERE file_path = ?",
                        (file_path,),
                    ).fetchone()
                    if existing_row is not None:
                        ranges_raw, pending_raw, recovery_raw, debit, _last_tid, _old_m, _old_s, rev = existing_row
                        if (ranges_raw and ranges_raw != "[]") or recovery_raw or debit or pending_raw == "legacy":
                            conn.rollback()
                            return _delegate_to_read_cache(payload, script_args)
                        cur = conn.execute(
                            "UPDATE file_reads SET mtime_ns=?, size_bytes=?, last_access=?, "
                            "last_tool_use_id=?, pending_read=?, revision=? "
                            "WHERE file_path=? AND revision=?",
                            (st.st_mtime_ns, st.st_size, now, tool_use_id, ticket, os.urandom(16).hex(), file_path, rev),
                        )
                        if cur.rowcount != 1:
                            conn.rollback()
                            return _delegate_to_read_cache(payload, script_args)
                    else:
                        conn.execute(
                            "INSERT OR REPLACE INTO file_reads "
                            "(file_path, mtime_ns, size_bytes, ranges_seen, tokens_est, read_count, "
                            "content_hash, last_access, last_tool_use_id, pending_read, revision) "
                            "VALUES (?, ?, ?, '[]', 0, 1, NULL, ?, ?, ?, ?)",
                            (file_path, st.st_mtime_ns, st.st_size, now, tool_use_id, ticket, os.urandom(16).hex()),
                        )
                    conn.commit()
                    return 0
                conn.rollback()
            finally:
                conn.close()
        except (sqlite3.Error, OSError, ValueError):
            return _delegate_to_read_cache(payload, script_args)

    # Brand-new DB or pending marker reset: fast-create new DB directly, fall back to SessionStore on reset.
    if not db_existed and _fast_create_db_and_insert(
        db_path, file_path, st, now, tool_use_id, ticket, payload.get("transcript_path"), marker_gen, ctx_gen
    ):
        return 0
    try:
        from session_store import SessionStore
        store = SessionStore(safe_sid, snapshot_dir=snap, busy_timeout_ms=50)
        try:
            reset_epoch = store.get_reset_epoch()
            # Brand-new session DB has zero pre-existing cached reads to compact;
            # anchor the compaction cursor at current transcript EOF.
            tpath = payload.get("transcript_path")
            if not db_existed and tpath and isinstance(tpath, str):
                try:
                    tsize = os.stat(tpath).st_size
                    store.set_meta(
                        "compact_scan_cursor",
                        json.dumps({"v": 2, "paths": {tpath: tsize}, "seen": []}),
                    )
                except OSError:
                    pass
            entry = {
                "mtime_ns": st.st_mtime_ns,
                "size_bytes": st.st_size,
                "ranges_seen": [],
                "tokens_est": 0,
                "read_count": 1,
                "revision": None,
                "last_access": now,
                "last_tool_use_id": tool_use_id,
                "pending_read": ticket,
            }
            store.upsert_file_entry(file_path, entry, expected_reset_epoch=reset_epoch)
        finally:
            store.close()
        return 0
    except Exception:
        return _delegate_to_read_cache(payload, script_args)
