"""Lean PostToolUse & PostToolUseFailure router (Speed Step 7).

Separates fast, SQLite-free accounting and targeted decisions from heavy
compression/archival modules so ordinary tool calls never import
``posttooluse_runner`` (1,095 lines), ``archive_result`` (1,649 lines),
``bash_compress`` (97 KB), ``read_cache`` (2,177 lines), or ``session_store``.

Every tool call that needs Bash compression, MCP archival, large-output
archival, read invalidation of a cached file, decision extraction, or a due
quality-cache tick falls through cleanly to ``posttooluse_runner`` with the
already-read stdin payload shared (stdin is read ONCE).
Python 3.9 compatible.
"""
from __future__ import annotations

import json
import os
import sys
import time
from itertools import islice

import hook_state_markers

_STDIN_MAX_BYTES = 5_242_880 + 262_144
_ARCHIVE_THRESHOLD = 4096
_QUALITY_THROTTLE_S = 120.0
_COMPILED_RES: dict[str, object] = {}


def _get_re(name: str):
    pat = _COMPILED_RES.get(name)
    if pat is not None:
        return pat
    import re
    if name == "failure":
        pat = re.compile(r"^Exit code (\d+)\n?(.*)$", re.DOTALL)
    elif name == "error":
        pat = re.compile(
            r"^.*(?:error|Error|ERROR|FAIL|FAILED|panic|exception|Exception"
            r"|TypeError|ValueError|KeyError|ImportError|ModuleNotFoundError"
            r"|SyntaxError|RuntimeError|AttributeError|NameError|OSError"
            r"|FileNotFoundError|PermissionError|ConnectionError"
            r"|traceback|Traceback).*$",
            re.MULTILINE,
        )
    elif name == "infra":
        pat = re.compile(
            r"\b(?:systemctl|nginx|docker|kubectl|service|daemon|launchctl"
            r"|brew|apt|apt-get|yum|dnf|pacman)\b"
        )
    elif name == "git":
        pat = re.compile(r"\bgit\s+(?:push|pull|merge|rebase|cherry-pick|tag)\b")
    else:
        pat = re.compile(r"\b(?:pip|npm|pnpm|yarn|bun|cargo|go)\s+(?:install|add|update|upgrade)\b")
    _COMPILED_RES[name] = pat
    return pat


_EDIT_TOOLS = frozenset({"Edit", "Write", "MultiEdit", "NotebookEdit"})
_READ_TOOLS = frozenset({"Read", "Glob", "Grep"})
_AGENT_TOOLS = frozenset({"Agent", "TaskCreate", "TaskUpdate", "TaskGet", "TaskList"})


def _snapshot_dir() -> str:
    return str(hook_state_markers.fast_snapshot_dir())


def _quality_throttle_due(session_id: str, _snap: str) -> bool:
    if not session_id:
        return False
    safe_sid = hook_state_markers._safe_sid(session_id)
    if not safe_sid:
        return False
    try:
        qdir = hook_state_markers.fast_runtime_home() / "token-optimizer"
        marker = qdir / f".quality-cache-throttle-{safe_sid}"
        if marker.is_file():
            return (time.time() - marker.stat().st_mtime) >= _QUALITY_THROTTLE_S
        qfile = qdir / f"quality-cache-{safe_sid}.json"
        if qfile.is_file():
            return (time.time() - qfile.stat().st_mtime) >= _QUALITY_THROTTLE_S
        return False
    except OSError:
        return False


def _below_archive_threshold(payload: dict[str, Any]) -> bool:
    if "__" in str(payload.get("tool_name", "")):
        return False
    value = payload.get("tool_response", "")
    if isinstance(value, str):
        return len(value) < _ARCHIVE_THRESHOLD
    if not isinstance(value, dict):
        return False
    # Nested Read file payloads (e.g. {"file": {"content": ...}}) or any large
    # dict response must delegate synchronously to archive_result.
    if "file" in value:
        return False
    values = [value.get(k, "") for k in ("stdout", "stderr", "error", "text", "output", "result", "content")]
    if not (all(isinstance(v, str) for v in values) and any(values)):
        return False
    # Check max single field AND combined text length conservatively so a
    # 4,096-char dict response never slips past archive_result.
    if max(map(len, values)) >= _ARCHIVE_THRESHOLD:
        return False
    if sum(map(len, values)) + 40 >= _ARCHIVE_THRESHOLD:
        return False
    return True


def _classify_tool(tool_name: str, command: str = "") -> str:
    if tool_name in _EDIT_TOOLS:
        return "edit"
    if tool_name in _READ_TOOLS:
        return "read"
    if tool_name in _AGENT_TOOLS:
        return "agent"
    if tool_name.startswith("mcp__"):
        return "mcp"
    if tool_name == "Bash":
        if _get_re("infra").search(command):
            return "bash_infra"
        if _get_re("git").search(command):
            return "bash_git"
        if _get_re("install").search(command):
            return "bash_install"
        return "bash_other"
    if tool_name in ("WebSearch", "WebFetch"):
        return "web"
    return "other"


def _spool_record_direct(snap: str, session_id: str, data: dict) -> bool:
    """Publish one session_store_spool record without importing sqlite3 or session_store.

    Returns False if spool is at/above the 32-entry high-water mark so caller
    can fall back to draining through SessionStore.
    """
    sid = hook_state_markers._safe_sid(session_id)
    if not sid:
        return True
    sdir = os.path.join(snap, "session-store", f"{sid}.spool")
    os.makedirs(sdir, exist_ok=True, mode=0o700)
    try:
        with os.scandir(sdir) as entries:
            count = sum(1 for _ in islice(entries, 32))
    except OSError:
        return False
    if count >= 31:
        return False
    eid = os.urandom(16).hex()
    record = dict(data, id=eid)
    raw = json.dumps(record, ensure_ascii=False).encode("utf-8")
    tmp = os.path.join(sdir, f"{eid}.{os.getpid()}.writing")
    pending = os.path.join(sdir, f"{eid}.pending")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw)
        os.replace(tmp, pending)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    if count >= 24:
        try:
            from pathlib import Path
            import hook_bg_queue
            hook_bg_queue.ensure_worker(Path(snap))
        except Exception:
            pass
    return True


def _delegate_to_runner(payload: dict[str, Any], hooks_dir: str) -> int:
    if hooks_dir not in sys.path:
        sys.path.insert(0, hooks_dir)
    import hook_io
    hook_io.read_stdin_hook_input = lambda *_a, **_k: dict(payload)
    import posttooluse_runner
    posttooluse_runner._read_hook_input = lambda: dict(payload)
    return int(posttooluse_runner.main() or 0)


_TRUNCATING_FIRST_CMDS = frozenset({"tail", "head", "wc", "grep", "egrep", "fgrep"})
_CMD_SECRET_MARKERS = (
    "=", ":", "@", "|", "--", "-u", "-p", "-a",
    "akia", "sk-", "ghp_", "gho_", "ghu_", "ghs_", "ghr_", "github_pat_",
    "npm_", "xox", "xapp-", "sk_live_", "sk_test_", "rk_live_", "hf_",
    "glpat-", "gldt-", "glrt-", "glcbt-", "glptt-", "glft-", "glimt-",
    "glagent-", "glsoat-", "bearer", "aiza", "ya29.", "eyj", "-----begin",
    "aws_secret", "secret_access_key", "secretaccesskey", "net ",
    "[credential redacted:",
)


def _custom_redaction_configured() -> bool:
    if os.environ.get("TOKEN_OPTIMIZER_REDACT_PATTERNS_FILE", "").strip():
        return True
    try:
        rhome = hook_state_markers.fast_runtime_home()
        if (rhome / "token-optimizer" / "redact-patterns.json").exists():
            return True
        sp = rhome / "settings.json"
        if sp.is_file():
            with open(sp, "rb") as fh:
                return b"TOKEN_OPTIMIZER_REDACT_PATTERNS_FILE" in fh.read(65536)
    except OSError:
        return True
    return False


def _command_may_have_secrets(cmd: str) -> bool:
    if _custom_redaction_configured() or "-U" in cmd:
        return True
    low = cmd.lower()
    return any(m in low for m in _CMD_SECRET_MARKERS)


def _can_fast_thrash(snap: str, sid: str, command: str, exit_code: int | None) -> bool:
    """True when fast thrash path guarantees 100% parity with thrash_guard.check()."""
    if not sid or not command or "<<" in command or "|" in command or exit_code is None:
        return False
    safe_sid = hook_state_markers._safe_sid(sid)
    if not safe_sid or safe_sid != sid:
        return False
    stripped = command.strip()
    if not stripped:
        return False
    first_tok = stripped.split(None, 1)[0].rsplit("/", 1)[-1]
    if first_tok in _TRUNCATING_FIRST_CMDS:
        return False
    # If any context reset marker exists, delegate to canonical SessionStore so
    # unapplied marker resets clear command_run_streaks before reading.
    rstate = hook_state_markers.read_reset_state(snap, safe_sid)
    try:
        if int(rstate.get("context_gen", 0)) > 0:
            return False
    except (TypeError, ValueError):
        return False
    return True


def _fast_thrash_check(snap: str, sid: str, command: str, output: str, exit_code: int | None) -> str | None:
    """Lean SQLite streak tracker matching thrash_guard.check() for simple commands.

    Redacts commands via ``credential_patterns.redact_credentials(..., command=True)``
    BEFORE persisting to SQLite or formatting nudges (fail-closed: never stores
    unredacted commands). Delegates piped commands, truncating filters, heredocs,
    unknown exit codes, or post-reset sessions to canonical ``thrash_guard.check``.
    """
    if not _can_fast_thrash(snap, sid, command, exit_code):
        return None
    safe_sid = hook_state_markers._safe_sid(sid)
    if not safe_sid or safe_sid != sid:
        return None
    import hashlib
    import sqlite3
    cmd_norm = command.strip()
    if not cmd_norm:
        return None
    if not output or len(output) < 2:
        return None
    is_fail = exit_code != 0

    # Fail-closed credential redaction BEFORE any SQLite write or nudge output.
    if _command_may_have_secrets(cmd_norm):
        try:
            from credential_patterns import redact_credentials
            safe_command = redact_credentials(cmd_norm, command=True)[:500]
        except Exception:
            return None
    else:
        safe_command = cmd_norm[:500]

    cmd_hash = hashlib.sha256(cmd_norm.encode("utf-8", "replace")).hexdigest()
    out_hash = hashlib.sha256(output.encode("utf-8", "replace")).hexdigest()
    db_path = os.path.join(snap, "session-store", f"{safe_sid}.db")
    os.makedirs(os.path.dirname(db_path), exist_ok=True, mode=0o700)
    now = time.time()
    fail_thresh = int(os.environ.get("TOKEN_OPTIMIZER_FAIL_STREAK_THRESHOLD", "3"))
    conn = sqlite3.connect(db_path, timeout=0.05)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS command_run_streaks ("
            "command_hash TEXT PRIMARY KEY, command_text TEXT NOT NULL, "
            "output_hash TEXT NOT NULL, streak INTEGER NOT NULL, "
            "nudged_streak INTEGER, last_ts REAL NOT NULL, "
            "fail_streak INTEGER NOT NULL DEFAULT 0, fail_nudged_streak INTEGER, "
            "inline_run_count INTEGER NOT NULL DEFAULT 0, inline_nudged_count INTEGER)"
        )
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT output_hash, streak, nudged_streak, last_ts, fail_streak, fail_nudged_streak "
            "FROM command_run_streaks WHERE command_hash = ?",
            (cmd_hash,),
        ).fetchone()
        fresh = row is None or (now - float(row[3] or 0.0)) > 1800.0
        workspace_changed = False
        if row is not None and not fresh and row[0] == out_hash:
            last_ts = float(row[3] or 0.0)
            # Check both fast-path edit marker (spooled edits) and SQLite activity_log.
            estate = hook_state_markers.read_edit_state(snap, safe_sid)
            try:
                if float(estate.get("ts", 0.0) or 0.0) > last_ts:
                    workspace_changed = True
            except (TypeError, ValueError):
                pass
            if not workspace_changed:
                try:
                    ed = conn.execute(
                        "SELECT 1 FROM activity_log WHERE tool_bucket = 'edit' AND timestamp > ? LIMIT 1",
                        (last_ts,),
                    ).fetchone()
                    workspace_changed = ed is not None
                except sqlite3.Error:
                    workspace_changed = False

        if row is not None and row[0] == out_hash and not fresh and not workspace_changed:
            streak = int(row[1]) + 1
            nudged_streak = int(row[2]) if row[2] is not None else None
        else:
            streak = 1
            nudged_streak = None

        fire_identical = streak >= 3 and (nudged_streak is None or streak >= nudged_streak + 3)

        if fresh:
            fail_streak = 1 if is_fail else 0
            fail_nudged = None
        elif not is_fail:
            fail_streak = 0
            fail_nudged = None
        elif row is not None and row[0] == out_hash:
            fail_streak = 0
            fail_nudged = None
        else:
            fail_streak = int(row[4] or 0) + 1
            fail_nudged = int(row[5]) if row[5] is not None else None

        fire_burn = (
            fail_streak >= fail_thresh
            and not fire_identical
            and (fail_nudged is None or fail_streak >= fail_nudged + fail_thresh)
        )

        label = safe_command[:60].replace("`", "'").replace("\n", " ").replace("\r", " ")
        nudge = None
        if fire_identical:
            nudged_streak = streak
            nudge = (
                f"[Token Optimizer: `{label}` has run {streak} times this session with "
                "byte-identical output. Before running again, state what you expect to "
                "differ; prefer a targeted edit over rewriting the whole file.]"
            )
        elif fire_burn:
            fail_nudged = fail_streak
            nudge = (
                f"[Token Optimizer: `{label}` has failed {fail_streak} times this session "
                "with different output. Re-running it will likely fail again; consider "
                "changing the approach, or state plainly what is blocking you.]"
            )
        conn.execute(
            "INSERT INTO command_run_streaks "
            "(command_hash, command_text, output_hash, streak, nudged_streak, last_ts, fail_streak, fail_nudged_streak) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(command_hash) DO UPDATE SET "
            "command_text=excluded.command_text, output_hash=excluded.output_hash, "
            "streak=excluded.streak, nudged_streak=excluded.nudged_streak, "
            "last_ts=excluded.last_ts, fail_streak=excluded.fail_streak, "
            "fail_nudged_streak=excluded.fail_nudged_streak",
            (cmd_hash, safe_command, out_hash, streak, nudged_streak, now, fail_streak, fail_nudged),
        )
        conn.commit()
        return nudge
    finally:
        conn.close()


def _handle_failure_fast(payload: dict[str, Any]) -> int:
    try:
        if str(payload.get("tool_name") or "") not in ("Bash", "PowerShell"):
            return 0
        raw_err = str(payload.get("error") or "")
        if not raw_err.startswith("Exit code "):
            return 0
        rest = raw_err[10:]
        nl = rest.find("\n")
        head = rest if nl == -1 else rest[:nl]
        if not head.isdigit():
            return 0
        exit_code = int(head)
        body = "" if nl == -1 else rest[nl + 1:]
        tool_input = payload.get("tool_input")
        command = str((tool_input if isinstance(tool_input, dict) else {}).get("command") or "")
        if not command:
            return 0
        sid = str(payload.get("session_id") or "")
        snap = _snapshot_dir()
        if _can_fast_thrash(snap, sid, command, exit_code):
            nudge = _fast_thrash_check(snap, sid, command, body, exit_code)
        else:
            if sid and not os.environ.get("CLAUDE_SESSION_ID"):
                os.environ["CLAUDE_SESSION_ID"] = sid
            from thrash_guard import check as _thrash_check
            nudge = _thrash_check(command, body, stderr="", exit_code=exit_code)
        if nudge:
            print(json.dumps({
                "hookSpecificOutput": {
                    "hookEventName": "PostToolUseFailure",
                    "additionalContext": nudge,
                }
            }))
    except Exception:
        pass
    return 0


def _db_has_cached_read_or_shadow(snap: str, session_id: str, file_path: str) -> bool:
    sid = hook_state_markers._safe_sid(session_id)
    if not sid:
        return False
    db_path = os.path.join(snap, "session-store", f"{sid}.db")
    if not os.path.isfile(db_path):
        return False
    import sqlite3
    try:
        conn = sqlite3.connect(hook_state_markers.sqlite_file_uri(db_path, "ro"), uri=True, timeout=0.025)
        try:
            if conn.execute("SELECT 1 FROM file_reads WHERE file_path = ? LIMIT 1", (file_path,)).fetchone():
                return True
            fp = hook_state_markers.file_fingerprint(file_path)
            if conn.execute(
                "SELECT 1 FROM session_meta WHERE key = ? LIMIT 1",
                (f"shadow_fr:sha256:{fp}",),
            ).fetchone():
                return True
            return False
        finally:
            conn.close()
    except (sqlite3.Error, OSError):
        return True  # fail-safe: let full read_cache handle it


def _small_response_no_decisions(tool_response: Any) -> tuple[bool, int]:
    """Return (is_small_non_decision_response, has_error_int)."""
    if isinstance(tool_response, str):
        if len(tool_response) > 500:
            return False, 0
        has_err = int(len(tool_response) >= 10 and bool(_get_re("error").search(tool_response)))
        return True, has_err
    return True, 0


def _fast_confirm_read(snap: str, payload: dict[str, Any]) -> bool:
    """Fast direct SQLite read-delivery confirmation for clean full reads.

    Returns True when confirmed (or definitively a no-op like failed/missing ticket),
    False to delegate to full ``read_delivery.confirm_read``.
    """
    if any(payload.get(k) for k in ("error", "is_error", "isError", "truncated", "isTruncated", "interrupted")) or payload.get("success") is False:
        return True
    tool_id = str(payload.get("tool_use_id") or "").strip()
    if not tool_id:
        return True
    args = payload.get("tool_input")
    if not isinstance(args, dict) or not args.get("file_path"):
        return True
    if int(args.get("offset") or 0) or int(args.get("limit") or 0):
        return False
    resp = payload.get("tool_response")
    if isinstance(resp, dict):
        if resp.get("success") is False or any(resp.get(k) for k in ("error", "is_error", "isError", "truncated", "isTruncated", "interrupted")):
            return True
        if "file" in resp:
            return False
        output = resp.get("content", resp.get("text"))
        if not isinstance(output, str):
            return False
    elif isinstance(resp, str):
        output = resp
    else:
        return True
    if not output:
        return True
    sid = str(payload.get("agent_id") or payload.get("session_id") or "")
    if not sid or sid == "unknown":
        return True
    safe_sid = hook_state_markers._safe_sid(sid) or "unknown"
    db_path = os.path.join(snap, "session-store", f"{safe_sid}.db")
    if not os.path.isfile(db_path):
        return True
    if hook_state_markers.read_reset_generation(snap, safe_sid) > 0:
        return False
    path = os.path.realpath(str(args["file_path"]))
    try:
        st = os.stat(path)
    except OSError:
        return True
    if st.st_size > 1_048_576:
        return False
    # Delegate delta-eligible code files so content_cache gets populated via read_delivery.
    if hook_state_markers.detect_language_fast(path) != "unknown":
        return False
    ticket = json.dumps([tool_id, 0, 0, [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns]], separators=(",", ":"))
    import hashlib
    import sqlite3
    try:
        with open(path, "rb") as fh:
            raw = fh.read(st.st_size + 1)
            fst, now = os.fstat(fh.fileno()), os.stat(path)  # ctime from the path: Windows' fstat has another
        if len(raw) != st.st_size or b"\0" in raw:
            return True
        if (fst.st_dev, fst.st_ino, fst.st_size, fst.st_mtime_ns, now.st_ctime_ns) != (
            st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns
        ):
            return True
        text = raw.decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return True
    if not (output == text or (text.endswith("\n") and output == text[:-1])):
        return False
    digest = hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()
    from token_estimate import estimate_file_tokens
    tokens_est = estimate_file_tokens(path, size_bytes=st.st_size, content=text)
    try:
        conn = sqlite3.connect(db_path, timeout=0.05)
        try:
            conn.execute("PRAGMA busy_timeout=50")
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT pending_read, recovery, delta_debit_tokens FROM file_reads WHERE file_path = ?",
                (path,),
            ).fetchone()
            if not row or row[0] != ticket:
                conn.rollback()
                return row is None or not row[0] or (row[0] != "legacy" and not str(row[0]).startswith("{"))
            if row[1] or row[2]:
                conn.rollback()
                return False
            if conn.execute(
                "SELECT 1 FROM hint_serves WHERE file_path = ? AND credited = 0 LIMIT 1",
                (path,),
            ).fetchone():
                conn.rollback()
                return False
            now_ts = time.time()
            conn.execute(
                "UPDATE file_reads SET pending_read='', ranges_seen='[[0, 0]]', content_hash=?, "
                "size_bytes=?, mtime_ns=?, tokens_est=?, last_access=?, "
                "last_replacement_fingerprint='', last_replacement_type='', repeat_replacement_count=0, "
                "last_structure_reason='', last_structure_confidence=0.0, consecutive_denials=0, "
                "delta_debit_tokens=0, recovery='', revision=? "
                "WHERE file_path=? AND pending_read=?",
                (digest, st.st_size, st.st_mtime_ns, tokens_est, now_ts, os.urandom(16).hex(), path, ticket),
            )
            # Match read_delivery.confirm_read: populate cached_content for delta-eligible
            # small non-sensitive files in the SAME transaction (zero extra SQLite opens).
            if st.st_size <= 512_000:
                c_row = conn.execute(
                    "SELECT content_hash FROM cached_content WHERE file_path = ?", (path,)
                ).fetchone()
                if c_row and c_row[0] != digest:
                    conn.execute("DELETE FROM cached_content WHERE file_path = ?", (path,))
                    c_row = None
                if c_row is None and hook_state_markers.fast_v5_flag(
                    "v5_delta_mode", "TOKEN_OPTIMIZER_READ_CACHE_DELTA", default=True
                ):
                    try:
                        from delta_diff import is_delta_eligible
                        if is_delta_eligible(path):
                            from credential_patterns import redact_credentials
                            safe_text = redact_credentials(text)
                            if safe_text is not None:
                                safe_hash = hashlib.sha256(safe_text.encode("utf-8", errors="replace")).hexdigest()
                                conn.execute(
                                    "INSERT OR REPLACE INTO cached_content (file_path, content, content_hash, cached_at) "
                                    "VALUES (?, ?, ?, ?)",
                                    (path, safe_text, safe_hash, now_ts),
                                )
                    except Exception:
                        pass
            conn.commit()
            return True
        finally:
            conn.close()
    except sqlite3.Error:
        return False


def _reuse_matching_store(holder: list, sid: str):
    """Return an open SessionStore from holder if its session_id matches sid."""
    if not holder:
        return None
    store = holder[0]
    safe_sid = hook_state_markers._safe_sid(sid) if sid else ""
    if safe_sid and getattr(store, "session_id", None) == safe_sid:
        return store
    try:
        store.close()
    except Exception:
        pass
    return None


def _run_intel_or_activity(snap: str, sid: str, payload: dict[str, Any], tool_name: str,
                           bucket: str, has_err: int, store, hooks_dir: str) -> int:
    """Run canonical context_intel on large string outputs; spool activity otherwise."""
    if not sid:
        return 0
    tool_response = payload.get("tool_response", "")
    if isinstance(tool_response, str) and len(tool_response) > 500:
        if os.environ.get("TOKEN_OPTIMIZER_HOOK_STARTED_WALL"):
            _spool_record_direct(snap, sid, {
                "kind": "activity", "tool_name": tool_name[:64], "bucket": bucket,
                "has_error": has_err, "timestamp": time.time(),
            })
            try:
                from pathlib import Path
                from credential_patterns import redact_credentials
                import hook_bg_queue
                tuid = str(payload.get("tool_use_id") or "")
                hook_bg_queue.publish_job(
                    Path(snap), "posttool_intel",
                    {"session_id": sid, "tool_name": tool_name, "tool_use_id": tuid,
                     "tool_response": redact_credentials(tool_response[:50_000])},
                    runtime=os.environ.get("TOKEN_OPTIMIZER_RUNTIME", "claude"), session_id=sid,
                    event_id=f"intel-{hook_state_markers._safe_sid(tuid) or os.urandom(8).hex()}",
                    durable=False, spawn_worker=False,
                )
            except Exception:
                pass
            return 0
        try:
            import context_intel
            context_intel.handle_post_tool_use(hook_input=payload, store=store)
            return 0
        except Exception:
            return 0
    if not _spool_record_direct(snap, sid, {
        "kind": "activity",
        "tool_name": tool_name[:64],
        "bucket": bucket,
        "has_error": has_err,
        "timestamp": time.time(),
    }):
        if store is not None:
            try:
                from _measure import session_store_spool
                session_store_spool.enqueue(store, {
                    "kind": "activity",
                    "tool_name": tool_name[:64],
                    "bucket": bucket,
                    "has_error": has_err,
                    "timestamp": time.time(),
                })
                return 0
            except Exception:
                pass
        return _delegate_to_runner(payload, hooks_dir)
    return 0


def _note_shown_lines(payload: dict[str, Any]) -> None:
    """What context_intel does for a Read: the Bash repeat check needs the lines it showed."""
    try:
        from carry_block_shrink import record_read_tool_output
        record_read_tool_output(payload)
    except Exception:
        pass


def _handle_read_posttool(snap: str, sid: str, payload: dict[str, Any], has_err: int, hooks_dir: str) -> int:
    # Any Read at/above archive threshold (including dict responses) runs
    # archive_result synchronously so R6 dictionary-Read archival is guaranteed.
    if not _below_archive_threshold(payload):
        holder: list = []
        try:
            import archive_result
            archive_result.archive_result(quiet=True, hook_input=payload, store_out=holder)
        except Exception:
            pass
        store = _reuse_matching_store(holder, sid)
        try:
            tool_response = payload.get("tool_response", "")
            if isinstance(tool_response, str) and len(tool_response) > 500 and sid:
                try:
                    import context_intel
                    context_intel.handle_post_tool_use(hook_input=payload, store=store)
                except Exception:
                    pass
                return 0
            if store is not None:
                try:
                    import read_delivery
                    read_delivery.confirm_read(payload, store)
                except Exception:
                    pass
            elif not _fast_confirm_read(snap, payload):
                try:
                    import read_delivery
                    read_delivery.confirm_read(payload)
                except Exception:
                    pass
            _note_shown_lines(payload)
            return _run_intel_or_activity(snap, sid, payload, "Read", "read", has_err, store, hooks_dir)
        finally:
            if store is not None:
                try:
                    store.close()
                except Exception:
                    pass
    tool_response = payload.get("tool_response", "")
    if isinstance(tool_response, str) and len(tool_response) > 500 and sid:
        try:
            import context_intel
            context_intel.handle_post_tool_use(hook_input=payload)
        except Exception:
            pass
        return 0
    if not _fast_confirm_read(snap, payload):
        try:
            import read_delivery
            read_delivery.confirm_read(payload)
        except Exception:
            pass
    _note_shown_lines(payload)
    if sid:
        if not _spool_record_direct(snap, sid, {
            "kind": "activity",
            "tool_name": "Read",
            "bucket": "read",
            "has_error": has_err,
            "timestamp": time.time(),
        }):
            return _delegate_to_runner(payload, hooks_dir)
    return 0


def _handle_mcp_posttool(snap: str, sid: str, payload: dict[str, Any], tool_name: str,
                         has_err: int, hooks_dir: str) -> int:
    holder: list = []
    try:
        import archive_result
        archive_result.archive_result(quiet=True, hook_input=payload, store_out=holder)
    except Exception:
        pass
    store = _reuse_matching_store(holder, sid)
    try:
        return _run_intel_or_activity(snap, sid, payload, tool_name, "mcp", has_err, store, hooks_dir)
    finally:
        if store is not None:
            try:
                store.close()
            except Exception:
                pass


def _saved_entry_copied(payload: dict[str, Any], sid: str) -> bool:
    from hook_fastpath import copy_saved_entry
    return copy_saved_entry(payload, sid)


def _handle_bash_posttool(snap: str, sid: str, payload: dict[str, Any], has_err: int, hooks_dir: str) -> int:
    # Gate before importing bash_compress_hook / bash_compress / visibility_rule:
    # small clean Bash outputs (<100 chars, no stderr/error/holdout/subagent)
    # cannot compress or archive; handle thrash + activity directly in stdlib.
    tool_input = payload.get("tool_input")
    cmd = str(tool_input.get("command", "")) if isinstance(tool_input, dict) else ""
    resp = payload.get("tool_response")
    if (
        isinstance(resp, dict)
        and not payload.get("is_error")
        and not payload.get("agent_id")
        and not os.environ.get("TOKEN_OPTIMIZER_HOLDOUT", "").strip()
        and not os.environ.get("TOKEN_OPTIMIZER_NO_UPDATED_TOOL_OUTPUT", "").strip()
        and not resp.get("interrupted", False)
        and not resp.get("isImage", False)
        and not any(resp.get(k) for k in ("is_error", "isError", "error", "cursor", "structuredContent", "binary"))
    ):
        stdout = resp.get("stdout", "") or ""
        stderr = resp.get("stderr", "") or ""
        ec = None
        ec_ok = True
        for k in ("exit_code", "exitCode", "returncode"):
            st = resp.get(k)
            if st is not None:
                try:
                    ec = int(st)
                except (TypeError, ValueError):
                    ec_ok = False
                    break
                if ec:
                    break
        if (
            ec_ok
            and ec in (None, 0)
            and isinstance(stdout, str)
            and isinstance(stderr, str)
            and not stderr
            and len(stdout) < 100
            and stdout[:1] != "/"  # may be a shell startup error: shell_noise decides
            and _below_archive_threshold(payload)
            and (not cmd or not stdout or len(stdout) < 2 or _can_fast_thrash(snap, sid, cmd, ec))
        ):
            if cmd and len(stdout) >= 2 and _can_fast_thrash(snap, sid, cmd, ec):
                try:
                    nudge = _fast_thrash_check(snap, sid, cmd, stdout, ec)
                    if nudge:
                        print(json.dumps({
                            "hookSpecificOutput": {
                                "hookEventName": "PostToolUse",
                                "additionalContext": nudge,
                                "updatedToolOutput": resp,
                            }
                        }))
                except Exception:
                    pass
            return _run_intel_or_activity(snap, sid, payload, "Bash", _classify_tool("Bash", cmd), has_err, None, hooks_dir)

    did_compress = False
    try:
        import bash_compress_hook
        if "archive_result" in sys.modules:  # a warm process keeps the previous call's entry
            sys.modules["archive_result"]._LAST_ARCHIVE_ENTRY = None
        did_compress = bool(bash_compress_hook.run_payload(payload))
    except Exception:
        pass
    holder: list = []
    if not _below_archive_threshold(payload) and not (did_compress and _saved_entry_copied(payload, sid)):
        try:
            import archive_result
            archive_result.archive_result(quiet=True, hook_input=payload, store_out=holder)
        except Exception:
            pass
    store = _reuse_matching_store(holder, sid)
    try:
        return _run_intel_or_activity(snap, sid, payload, "Bash", _classify_tool("Bash", cmd), has_err, store, hooks_dir)
    finally:
        if store is not None:
            try:
                store.close()
            except Exception:
                pass


def main(hooks_dir: str) -> int:
    payload = hook_state_markers.without_script_result(hook_state_markers.read_stdin_json(_STDIN_MAX_BYTES))
    if not payload:
        return 0
    mark = hook_state_markers._safe_sid(str(payload.get("session_id") or "")) + ".pending"
    if os.path.exists(os.path.join(_snapshot_dir(), "postcompact-note", mark)):
        import postcompact_note
        return postcompact_note.run_with_note(payload, _snapshot_dir(), lambda: _route(payload, hooks_dir))
    return _route(payload, hooks_dir)


def _route(payload: dict[str, Any], hooks_dir: str) -> int:
    if payload.get("hook_event_name") == "PostToolUseFailure":
        return _handle_failure_fast(payload)

    tool_name = str(payload.get("tool_name") or "")
    sid = str(payload.get("session_id") or "")
    snap = _snapshot_dir()
    # If coverage funnel or quality throttle tick is due, use full runner.
    if os.environ.get("TOKEN_OPTIMIZER_COVERAGE_FUNNEL", "").strip() == "1":
        return _delegate_to_runner(payload, hooks_dir)
    if _quality_throttle_due(sid, snap):
        return _delegate_to_runner(payload, hooks_dir)

    # 1. Agent: matches ONLY archive_result + quality-cache (not context_intel).
    if tool_name == "Agent":
        if _below_archive_threshold(payload):
            return 0
        try:
            import archive_result
            archive_result.archive_result(quiet=True, hook_input=payload)
        except Exception:
            pass
        return 0

    tool_response = payload.get("tool_response", "")
    small_resp, has_err = _small_response_no_decisions(tool_response)

    # 1b. MCP tools: archive_result + shared-store context_intel directly.
    if "__" in tool_name:
        return _handle_mcp_posttool(snap, sid, payload, tool_name, has_err, hooks_dir)

    # 2. Glob, Grep, PowerShell (small native result, no decision extraction).
    if tool_name in ("Glob", "Grep", "PowerShell"):
        if small_resp and _below_archive_threshold(payload):
            if sid:
                tool_input = payload.get("tool_input")
                cmd = str(tool_input.get("command", "")) if (tool_name == "PowerShell" and isinstance(tool_input, dict)) else ""
                ok = _spool_record_direct(snap, sid, {
                    "kind": "activity",
                    "tool_name": tool_name[:64],
                    "bucket": _classify_tool(tool_name, cmd),
                    "has_error": has_err,
                    "timestamp": time.time(),
                })
                if not ok:
                    return _delegate_to_runner(payload, hooks_dir)
            return 0
        return _delegate_to_runner(payload, hooks_dir)

    # 3. Edit, Write, MultiEdit, NotebookEdit: publish immediate edit marker +
    # spool records; skip importing 2,177-line read_cache.py when file is not cached.
    if tool_name in _EDIT_TOOLS and small_resp:
        tool_input = payload.get("tool_input")
        raw_path = tool_input.get("file_path", "") if isinstance(tool_input, dict) else ""
        file_path = os.path.realpath(raw_path) if isinstance(raw_path, str) and raw_path else ""
        cache_sid = str(payload.get("agent_id") or sid or "unknown")
        if file_path and cache_sid and cache_sid != "unknown":
            try:
                st = os.stat(file_path)
                hook_state_markers.publish_edit_marker(
                    snap, cache_sid, file_path, mtime_ns=st.st_mtime_ns, size_bytes=st.st_size
                )
            except OSError:
                hook_state_markers.publish_edit_marker(snap, cache_sid, file_path)
        if file_path and _db_has_cached_read_or_shadow(snap, cache_sid, file_path):
            return _delegate_to_runner(payload, hooks_dir)
        # File not in file_reads and no shadow_fr marker: spool file_edit + activity directly.
        if file_path and cache_sid and cache_sid != "unknown":
            fp = hook_state_markers.file_fingerprint(file_path)
            if not _spool_record_direct(snap, cache_sid, {"kind": "file_edit", "fingerprint": fp}):
                return _delegate_to_runner(payload, hooks_dir)
        if sid:
            if not _spool_record_direct(snap, sid, {
                "kind": "activity",
                "tool_name": tool_name[:64],
                "bucket": "edit",
                "has_error": has_err,
                "timestamp": time.time(),
            }):
                return _delegate_to_runner(payload, hooks_dir)
        return 0

    # 4. Codex PostToolUse Bash (updatedToolOutput disabled, small output):
    # record thrash state + activity spool without importing bash_compress or archive_result.
    if (
        tool_name == "Bash"
        and os.environ.get("TOKEN_OPTIMIZER_NO_UPDATED_TOOL_OUTPUT", "").strip()
        and small_resp
        and _below_archive_threshold(payload)
    ):
        tool_input = payload.get("tool_input")
        cmd = str(tool_input.get("command", "")) if isinstance(tool_input, dict) else ""
        if sid:
            if not os.environ.get("CLAUDE_SESSION_ID"):
                os.environ["CLAUDE_SESSION_ID"] = sid
            try:
                stdout_text = tool_response.get("stdout", "") if isinstance(tool_response, dict) else str(tool_response or "")
                stderr_text = tool_response.get("stderr", "") if isinstance(tool_response, dict) else ""
                exit_code = tool_response.get("exit_code") if isinstance(tool_response, dict) else None
                if cmd and (len(stdout_text) >= 2 or (exit_code is not None and exit_code != 0)):
                    if _can_fast_thrash(snap, sid, cmd, exit_code):
                        _fast_thrash_check(snap, sid, cmd, stdout_text, exit_code)
                    else:
                        from thrash_guard import check as _thrash_check
                        _thrash_check(cmd, stdout_text, stderr=stderr_text, exit_code=exit_code)
            except Exception:
                pass
            if not _spool_record_direct(snap, sid, {
                "kind": "activity",
                "tool_name": "Bash",
                "bucket": _classify_tool("Bash", cmd),
                "has_error": has_err,
                "timestamp": time.time(),
            }):
                return _delegate_to_runner(payload, hooks_dir)
        return 0

    # 4b. Claude / large Bash: shared canonical pipeline (bash_compress + archive + activity/intel).
    if tool_name == "Bash":
        return _handle_bash_posttool(snap, sid, payload, has_err, hooks_dir)

    # 5. PostToolUse Read: synchronous archive (when >= 4096) + delivery confirmation + activity/intel.
    if tool_name == "Read":
        return _handle_read_posttool(snap, sid, payload, has_err, hooks_dir)

    # 6. Any other small unhandled tool: spool activity directly.
    if small_resp and _below_archive_threshold(payload):
        if sid:
            if not _spool_record_direct(snap, sid, {
                "kind": "activity",
                "tool_name": tool_name[:64],
                "bucket": _classify_tool(tool_name),
                "has_error": has_err,
                "timestamp": time.time(),
            }):
                return _delegate_to_runner(payload, hooks_dir)
        return 0

    return _delegate_to_runner(payload, hooks_dir)
