"""Bounded, incremental, measure-free Stop / StopFailure / SessionEnd / preCompact capture (Speed Step 10).

Eliminates the 65-75 ms ``measure.py`` import and 500-1,100 ms cold compiler
wait from ``Stop``, ``StopFailure``, ``SessionEnd``, ``Codex Stop``, and
``Cursor preCompact``.

Guarantees:
  - Strict transcript path confinement per runtime (no symlinks, no escapes).
  - Anchored incremental extraction cursor (dev, ino, offset, 4 KB SHA-256)
    so warm runs read only appended lines (0 bytes when unchanged) and cold
    large runs finish in ~10-15 ms.
  - Fail-closed credential redaction via ``credential_patterns``; emits
    ``systemMessage`` warning on ``StopFailure`` when custom redaction refuses.
  - Atomic checkpoint ``.md`` + ``.json`` sidecar write (0o600) visible
    immediately to a subsequent ``SessionStart`` restore.
  - Lean ``SessionEnd`` end-marker write + detached flush worker (preserving
    cloud-safe synchronous fallback on ephemeral VMs).
Python 3.9 compatible.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path

import hook_state_markers

_ANCHOR_BYTES = 4096
_MAX_LINE_BYTES = 8 * 1024 * 1024
_MAX_CURSOR_ITEMS = 12
_PATCH_FILE_RE = re.compile(r"\*\*\*\s+(?:Update|Add|Delete)\s+File:\s+([^\r\n]+)")
_SAFE_TRIGGER_RE = re.compile(r"[^A-Za-z0-9_-]+")


def _runtime_home(runtime: str) -> str:
    home = os.environ.get("HOME") or os.path.expanduser("~")
    if runtime == "codex":
        raw = os.environ.get("CODEX_HOME", "").strip()
        return raw if (raw and os.path.isabs(raw)) else os.path.join(home, ".codex")
    if runtime == "cursor":
        raw = os.environ.get("TOKEN_OPTIMIZER_CURSOR_HOME", "").strip()
        return raw if (raw and os.path.isabs(raw)) else os.path.join(home, ".cursor")
    raw = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    return raw if (raw and os.path.isabs(raw)) else os.path.join(home, ".claude")


def _snapshot_dir(runtime: str) -> str:
    env_dir = os.environ.get("TOKEN_OPTIMIZER_SNAPSHOT_DIR", "").strip()
    if env_dir:
        return env_dir
    return os.path.join(_runtime_home(runtime), "token-optimizer")


def _confined_transcript(transcript_path: str, runtime: str) -> str | None:
    if not transcript_path or not isinstance(transcript_path, str):
        return None
    try:
        if os.path.islink(transcript_path) or not os.path.isfile(transcript_path):
            return None
        rhome = _runtime_home(runtime)
        allowed_sub = "sessions" if runtime == "codex" else "projects"
        allowed_root = os.path.realpath(os.path.join(rhome, allowed_sub))
        resolved = os.path.realpath(transcript_path)
        if not (resolved == allowed_root or resolved.startswith(allowed_root + os.sep)):
            return None
        return resolved
    except OSError:
        return None


def _anchor(fh, offset: int) -> str:
    if offset <= 0:
        return ""
    start = max(0, offset - _ANCHOR_BYTES)
    fh.seek(start)
    return hashlib.sha256(fh.read(offset - start)).hexdigest()


def _atomic_write_bytes(path: str, data: bytes) -> bool:
    parent = os.path.dirname(path)
    try:
        os.makedirs(parent, exist_ok=True, mode=0o700)
        tmp = os.path.join(parent, f".{os.path.basename(path)}.{os.getpid()}.{os.urandom(6).hex()}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
            os.replace(tmp, path)
            return True
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            return False
    except OSError:
        return False


def _add_unique(lst: list[str], item: str, cap: int = _MAX_CURSOR_ITEMS) -> None:
    s = item.strip()
    if not s:
        return
    if s in lst:
        lst.remove(s)
    lst.append(s)
    if len(lst) > cap:
        del lst[:-cap]


def _extract_record_signals(rec: dict, runtime: str) -> tuple[list[str], list[str], list[str], str]:
    """Return (prompts, files_read, files_modified, assistant_text) for one JSONL record."""
    prompts: list[str] = []
    reads: list[str] = []
    mods: list[str] = []
    last_asst = ""

    if runtime == "cursor":
        role = rec.get("role")
        msg = rec.get("message")
        if isinstance(role, str) and isinstance(msg, dict):
            content = msg.get("content")
            if isinstance(content, str) and content.strip():
                if role == "user":
                    prompts.append(content.strip()[:240])
                elif role == "assistant":
                    last_asst = content.strip()[:300]
            elif isinstance(content, list):
                for blk in content:
                    if not isinstance(blk, dict):
                        continue
                    bt = blk.get("type")
                    if bt == "text":
                        t = blk.get("text")
                        if isinstance(t, str) and t.strip():
                            if role == "user":
                                prompts.append(t.strip()[:240])
                            elif role == "assistant":
                                last_asst = t.strip()[:300]
                    elif bt == "tool_use":
                        name = str(blk.get("name") or "")
                        inp = blk.get("input") if isinstance(blk.get("input"), dict) else {}
                        fp = inp.get("file_path") or inp.get("path")
                        if isinstance(fp, str) and fp:
                            if name in ("Edit", "Write", "MultiEdit", "NotebookEdit", "StrReplace"):
                                mods.append(fp)
                            else:
                                reads.append(fp)
        return prompts, reads, mods, last_asst

    rtype = rec.get("type")
    if runtime == "codex" or rtype in ("response_item", "event_msg"):
        pl = rec.get("payload")
        if isinstance(pl, dict):
            pt = pl.get("type")
            if rtype == "event_msg" and pt == "user_message":
                m = pl.get("message")
                if isinstance(m, str) and m.strip():
                    prompts.append(m.strip()[:240])
            elif pt == "message":
                role = pl.get("role")
                for blk in pl.get("content") or ():
                    if isinstance(blk, dict):
                        t = blk.get("text")
                        if isinstance(t, str) and t.strip():
                            if role == "user":
                                prompts.append(t.strip()[:240])
                            elif role == "assistant":
                                last_asst = t.strip()[:300]
            elif pt == "custom_tool_call" and pl.get("name") == "apply_patch":
                raw_patch = str(pl.get("input") or "")
                for match in _PATCH_FILE_RE.findall(raw_patch):
                    mods.append(match.strip())
            elif pt == "function_call":
                raw_args = pl.get("arguments")
                if isinstance(raw_args, str) and "file_path" in raw_args:
                    try:
                        parsed = json.loads(raw_args)
                        fp = parsed.get("file_path") if isinstance(parsed, dict) else None
                        if isinstance(fp, str) and fp:
                            reads.append(fp)
                    except ValueError:
                        pass
        return prompts, reads, mods, last_asst

    # Claude Code native record
    msg = rec.get("message")
    if not isinstance(msg, dict):
        return prompts, reads, mods, last_asst
    content = msg.get("content")
    if rtype == "user":
        if isinstance(content, str) and content.strip():
            prompts.append(content.strip()[:240])
        elif isinstance(content, list):
            for blk in content:
                if isinstance(blk, dict) and blk.get("type") == "text":
                    t = blk.get("text")
                    if isinstance(t, str) and t.strip():
                        prompts.append(t.strip()[:240])
    elif rtype == "assistant" and isinstance(content, list):
        for blk in content:
            if not isinstance(blk, dict):
                continue
            bt = blk.get("type")
            if bt == "text":
                t = blk.get("text")
                if isinstance(t, str) and t.strip():
                    last_asst = t.strip()[:300]
            elif bt == "tool_use":
                name = str(blk.get("name") or "")
                inp = blk.get("input") if isinstance(blk.get("input"), dict) else {}
                fp = inp.get("file_path") or inp.get("path")
                if isinstance(fp, str) and fp:
                    if name in ("Edit", "Write", "MultiEdit", "NotebookEdit"):
                        mods.append(fp)
                    else:
                        reads.append(fp)
    return prompts, reads, mods, last_asst


def extract_state_incremental(transcript_path: str, cursor_path: str, runtime: str) -> dict | None:
    """Extract session checkpoint state incrementally using an anchored cursor."""
    state = {
        "v": 1, "offset": 0, "device": 0, "inode": 0, "anchor": "",
        "recent_prompts": [], "files_read": [], "files_modified": [],
        "last_assistant": "", "accepted_lines": 0,
    }
    try:
        if os.path.isfile(cursor_path):
            prev = json.loads(Path(cursor_path).read_text(encoding="utf-8", errors="replace"))
        else:
            prev = None
    except (OSError, ValueError):
        prev = None

    try:
        with open(transcript_path, "rb") as fh:
            st = os.fstat(fh.fileno())
            size = st.st_size
            resumed = False
            if isinstance(prev, dict) and prev.get("v") == 1:
                try:
                    poff = int(prev.get("offset", -1))
                    if (
                        0 <= poff <= size
                        and int(prev.get("device", -1)) == st.st_dev
                        and int(prev.get("inode", -1)) == st.st_ino
                        and _anchor(fh, poff) == str(prev.get("anchor", ""))
                    ):
                        state = {
                            **prev,
                            "recent_prompts": list(prev.get("recent_prompts") or []),
                            "files_read": list(prev.get("files_read") or []),
                            "files_modified": list(prev.get("files_modified") or []),
                        }
                        resumed = True
                except (ValueError, TypeError, OSError):
                    resumed = False

            offset = int(state["offset"]) if resumed else 0
            if offset < size:
                fh.seek(offset)
                line_memo: dict[bytes, tuple[list[str], list[str], list[str], str, int]] = {}
                while True:
                    line_start = fh.tell()
                    raw = fh.readline(_MAX_LINE_BYTES + 1)
                    if not raw:
                        break
                    if len(raw) > _MAX_LINE_BYTES:
                        while raw and not raw.endswith(b"\n"):
                            raw = fh.readline(65536)
                        if not raw.endswith(b"\n"):
                            fh.seek(line_start)
                            break
                        offset = fh.tell()
                        continue
                    if not raw.endswith(b"\n"):
                        fh.seek(line_start)
                        break
                    offset = fh.tell()
                    cached = line_memo.get(raw) if len(raw) <= 65536 else None
                    if cached is not None:
                        pr, rd, md, la, acc = cached
                    else:
                        stripped = raw.strip()
                        if not stripped:
                            continue
                        try:
                            rec = json.loads(stripped)
                        except ValueError:
                            continue
                        if not isinstance(rec, dict):
                            continue
                        pr, rd, md, la = _extract_record_signals(rec, runtime)
                        acc = 1 if (pr or rd or md or la) else 0
                        if len(raw) <= 65536:
                            if len(line_memo) >= 64:
                                line_memo.clear()
                            line_memo[raw] = (pr, rd, md, la, acc)
                    state["accepted_lines"] += acc
                    for p in pr:
                        _add_unique(state["recent_prompts"], p, cap=6)
                    for r in rd:
                        _add_unique(state["files_read"], r, cap=12)
                    for m in md:
                        _add_unique(state["files_modified"], m, cap=12)
                    if la:
                        state["last_assistant"] = la

            state["offset"] = offset
            state["device"] = st.st_dev
            state["inode"] = st.st_ino
            state["anchor"] = _anchor(fh, offset)
    except OSError:
        return None

    _atomic_write_bytes(cursor_path, json.dumps(state, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    return state


def capture_checkpoint_fast(
    *,
    session_id: str,
    transcript_path: str,
    trigger: str,
    cwd: str,
    runtime: str,
    emit_redaction_warning: bool = False,
) -> str | None:
    """Capture a redacted checkpoint ``.md`` + ``.json`` sidecar atomically.

    Returns the checkpoint path on success, or None (fail-closed on redaction failure).
    """
    safe_sid = hook_state_markers._safe_sid(session_id) or "unknown"
    safe_trigger = _SAFE_TRIGGER_RE.sub("-", str(trigger or "stop")).strip("-")[:32] or "stop"
    confined = _confined_transcript(transcript_path, runtime)
    if confined is None:
        return None

    snap = _snapshot_dir(runtime)
    cursor_path = os.path.join(snap, "session-store", f"{safe_sid}.cp_cursor.json")
    raw_state = extract_state_incremental(confined, cursor_path, runtime)
    if raw_state is None:
        return None
    if runtime == "cursor" and int(raw_state.get("accepted_lines", 0)) == 0:
        return None

    # Fail-closed credential redaction (matches _measure.continuity.compact_capture).
    try:
        from credential_patterns import RedactionConfigError, pop_redaction_warning, redact_credentials_deep
        redacted = redact_credentials_deep({
            "session_id": safe_sid,
            "project_cwd": cwd,
            "recent_prompts": raw_state["recent_prompts"],
            "files_read": raw_state["files_read"],
            "files_modified": raw_state["files_modified"],
            "last_assistant": raw_state["last_assistant"],
        })
    except Exception as exc:
        if emit_redaction_warning:
            msg = f"[Token Optimizer] Checkpoint skipped: credential redaction unavailable ({type(exc).__name__})."
            print(json.dumps({"systemMessage": msg}))
        return None

    now = datetime.now().astimezone()
    ts = now.strftime("%Y-%m-%dT%H:%M:%S%z")
    ts_file = now.strftime("%Y%m%d-%H%M%S") + "-u" + os.urandom(8).hex()
    trigger_suffix = f"-{safe_trigger}" if safe_trigger != "auto" else ""

    cp_dir = os.path.join(_runtime_home(runtime), "token-optimizer", "checkpoints")
    stem = f"{safe_sid}-{ts_file}{trigger_suffix}"
    md_path = os.path.join(cp_dir, f"{stem}.md")
    json_path = os.path.join(cp_dir, f"{stem}.json")

    lines = [
        f"# Session State Checkpoint ({safe_sid})",
        f"Generated: {ts} | Trigger: {safe_trigger}",
        "",
        "## Active Work",
        f"- Project: {redacted['project_cwd']}",
    ]
    if redacted["files_modified"]:
        lines.append("")
        lines.append("## Modified Files")
        for f in redacted["files_modified"]:
            lines.append(f"- {f}")
    if redacted["files_read"]:
        lines.append("")
        lines.append("## Key Files Read")
        for f in redacted["files_read"]:
            lines.append(f"- {f}")
    if redacted["recent_prompts"]:
        lines.append("")
        lines.append("## Recent Prompts")
        for p in redacted["recent_prompts"][-3:]:
            lines.append(f"- {p}")
    if redacted["last_assistant"]:
        lines.append("")
        lines.append("## Last assistant statement (no tracked next step)")
        lines.append(redacted["last_assistant"])

    md_bytes = ("\n".join(lines) + "\n").encode("utf-8")
    sidecar = {
        "session_id": safe_sid,
        "trigger": safe_trigger,
        "generated": ts,
        "project_cwd": redacted["project_cwd"],
        "files_modified": redacted["files_modified"],
        "files_read": redacted["files_read"],
        "recent_prompts": redacted["recent_prompts"],
        "continuation": redacted["last_assistant"],
    }
    side_bytes = json.dumps(sidecar, ensure_ascii=False).encode("utf-8")

    if not _atomic_write_bytes(md_path, md_bytes):
        return None
    _atomic_write_bytes(json_path, side_bytes)
    return md_path


def _mark_session_ended(snap_dir: str, session_id: str) -> None:
    sid = hook_state_markers._safe_sid(session_id)
    if not sid:
        return
    marker = os.path.join(snap_dir, "keepwarm", f"ended-{sid}")
    _atomic_write_bytes(marker, f"{time.time():.3f}\n".encode("ascii"))


def _spawn_detached_flush(scripts_dir: str, runtime: str, trigger: str, sid: str, tpath: str) -> bool:
    """Spawn detached session-end-flush-worker without importing subprocess on POSIX."""
    measure_py = os.path.join(scripts_dir, "measure.py")
    if not os.path.isfile(measure_py):
        return False
    py = sys.executable or "python3"
    argv = [py, "-S", "-I", "-X", "utf8", measure_py, "session-end-flush-worker", "--trigger", trigger, "--defer"]
    if sid:
        argv.extend(["--session-id", sid])
    if tpath:
        argv.extend(["--transcript-path", tpath])
    env = {**os.environ, "TOKEN_OPTIMIZER_RUNTIME": runtime}
    env.pop("TOKEN_OPTIMIZER_HOOK", None)
    env.pop("TOKEN_OPTIMIZER_HOOK_STARTED_WALL", None)
    if "TOKEN_OPTIMIZER_HOOK_PARENT_PID" not in env:
        pid = os.getppid()
        env["TOKEN_OPTIMIZER_HOOK_PARENT_PID"] = str(pid)
        if pid > 1:
            try:
                from process_identity import process_start
                stamp = process_start(pid)
                if stamp and os.getppid() == pid:
                    env["TOKEN_OPTIMIZER_HOOK_PARENT_START"] = stamp
            except Exception:
                pass
    if os.name == "posix" and hasattr(os, "posix_spawn"):
        try:
            devnull = os.open(os.devnull, os.O_RDWR)
            try:
                file_actions = [
                    (os.POSIX_SPAWN_DUP2, devnull, 0),
                    (os.POSIX_SPAWN_DUP2, devnull, 1),
                    (os.POSIX_SPAWN_DUP2, devnull, 2),
                ]
                if devnull > 2:
                    file_actions.append((os.POSIX_SPAWN_CLOSE, devnull))
                os.posix_spawn(py, argv, env, file_actions=file_actions, setsid=True)
                return True
            finally:
                os.close(devnull)
        except (OSError, AttributeError, TypeError):
            pass
    try:
        import subprocess
        from spawn_utils import spawn_detached
        return spawn_detached(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
            close_fds=(os.name != "nt"),
        ) is not None
    except Exception:
        return False


def handle_stop_or_session_end(scripts_dir: str, hooks_dir: str, runtime: str = "claude") -> int:
    """Lean Stop + SessionEnd entry point dispatched from fast_dispatch.py."""
    payload = hook_state_markers.read_stdin_json(1_000_000)
    if not isinstance(payload, dict):
        payload = {}
    event = str(payload.get("hook_event_name") or "").strip().lower()
    sid = str(payload.get("session_id") or os.environ.get("CLAUDE_SESSION_ID") or "").strip()
    tpath = str(payload.get("transcript_path") or "").strip()
    cwd = str(payload.get("cwd") or os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd())
    snap = _snapshot_dir(runtime)

    if event == "sessionend":
        _mark_session_ended(snap, sid)
        # Preserve cloud-safe synchronous fallback on remote VMs.
        if os.environ.get("CLAUDE_CODE_REMOTE", "").strip().lower() in ("1", "true", "yes", "on"):
            if hooks_dir not in sys.path:
                sys.path.insert(0, hooks_dir)
            import session_end
            session_end._payload = payload
            import stop_runner
            return int(stop_runner.main() or 0)
        _spawn_detached_flush(scripts_dir, runtime, "end", sid, tpath)
        return 0

    # Stop event: capture redacted checkpoint atomically so immediate next-session
    # restore always succeeds.
    if tpath:
        capture_checkpoint_fast(
            session_id=sid,
            transcript_path=tpath,
            trigger="stop",
            cwd=cwd,
            runtime=runtime,
            emit_redaction_warning=False,
        )
    # Coalesce background flush/keepwarm work: only spawn flush worker if keepwarm
    # is configured or flush throttle has expired (prevents fork storms on busy turns).
    kw_cfg = os.path.join(snap, "keepwarm", "config.json")
    flush_stamp = os.path.join(snap, "session-store", ".last-stop-flush")
    need_flush = os.path.isfile(kw_cfg)
    if not need_flush:
        try:
            need_flush = (time.time() - os.stat(flush_stamp).st_mtime) >= 60.0
        except OSError:
            need_flush = False  # Don't spawn cold flush worker on brand-new session's first Stop
    if need_flush:
        _atomic_write_bytes(flush_stamp, f"{time.time():.3f}\n".encode("ascii"))
        _spawn_detached_flush(scripts_dir, runtime, "stop", sid, tpath)
    return 0


def handle_stop_failure(runtime: str = "claude") -> int:
    """Lean StopFailure entry point for ``measure.py compact-capture --trigger stop-failure --quiet``."""
    payload = hook_state_markers.read_stdin_json(1_000_000)
    if not isinstance(payload, dict):
        payload = {}
    sid = str(payload.get("session_id") or os.environ.get("CLAUDE_SESSION_ID") or "").strip()
    tpath = str(payload.get("transcript_path") or "").strip()
    cwd = str(payload.get("cwd") or os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd())
    if tpath:
        capture_checkpoint_fast(
            session_id=sid,
            transcript_path=tpath,
            trigger="stop-failure",
            cwd=cwd,
            runtime=runtime,
            emit_redaction_warning=True,
        )
    return 0
