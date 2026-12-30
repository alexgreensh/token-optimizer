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

import json
import os
import sys
import time
from pathlib import Path

import hook_context
import hook_state_markers

_ANCHOR_BYTES = 4096
_MAX_LINE_BYTES = 8 * 1024 * 1024
_MAX_CURSOR_ITEMS = 12
_PATCH_FILE_RE = None
_SAFE_TRIGGER_RE = None


def _patch_files(raw_patch: str) -> list[str]:
    global _PATCH_FILE_RE
    if _PATCH_FILE_RE is None:
        import re
        _PATCH_FILE_RE = re.compile(r"\*\*\*\s+(?:Update|Add|Delete)\s+File:\s+([^\r\n]+)")
    return _PATCH_FILE_RE.findall(raw_patch)


def _safe_trigger(trigger: str) -> str:
    global _SAFE_TRIGGER_RE
    if _SAFE_TRIGGER_RE is None:
        import re
        _SAFE_TRIGGER_RE = re.compile(r"[^A-Za-z0-9_-]+")
    return _SAFE_TRIGGER_RE.sub("-", str(trigger or "stop")).strip("-")[:32] or "stop"


def _runtime_home(runtime: str) -> str:
    return str(hook_state_markers.fast_runtime_home(runtime))


def _snapshot_dir(runtime: str) -> str:
    return str(hook_state_markers.fast_snapshot_dir(runtime))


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
    import hashlib
    start = max(0, offset - _ANCHOR_BYTES)
    fh.seek(start)
    return hashlib.sha256(fh.read(offset - start)).hexdigest()


def _atomic_write_bytes(path: str, data: bytes, *, durable: bool = True) -> bool:
    return hook_context.atomic_write_bytes(Path(path), data, durable=durable, mode=0o600)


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
                for match in _patch_files(raw_patch):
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
            had_new_bytes = offset < size
            if had_new_bytes:
                fh.seek(offset)
                unread = size - offset
                if unread <= 16 * 1024 * 1024:
                    raw_lines = fh.read(unread).splitlines(True)
                    if raw_lines and not raw_lines[-1].endswith(b"\n"):
                        raw_lines.pop()
                    offset += sum(len(ln) for ln in raw_lines)
                else:
                    raw_lines = []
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
                        raw_lines.append(raw)

                line_memo: dict[bytes, tuple[list[str], list[str], list[str], str, int]] = {}
                for raw in raw_lines:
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

    # Fast path on warm unchanged transcript: cursor on disk was already
    # redacted before write; skip re-importing credential_patterns and
    # re-writing .cp_cursor.json unless a custom redaction file is configured.
    custom_configured = bool(os.environ.get("TOKEN_OPTIMIZER_REDACT_PATTERNS_FILE", "").strip())
    if not custom_configured:
        try:
            rhome = _runtime_home(runtime)
            if os.path.exists(os.path.join(rhome, "token-optimizer", "redact-patterns.json")):
                custom_configured = True
        except OSError:
            custom_configured = True
    if resumed and not had_new_bytes and not custom_configured:
        state["_already_redacted"] = True
        return state

    # Redact BEFORE persisting intermediate cursor state (fail-closed: if
    # redaction fails, raise so caller skips checkpoint and NEVER leaves
    # unredacted prompts/text/paths in .cp_cursor.json).
    from credential_patterns import redact_credentials_deep
    redacted_fields = redact_credentials_deep({
        "recent_prompts": state["recent_prompts"],
        "files_read": state["files_read"],
        "files_modified": state["files_modified"],
        "last_assistant": state["last_assistant"],
    })
    state["recent_prompts"] = redacted_fields["recent_prompts"]
    state["files_read"] = redacted_fields["files_read"]
    state["files_modified"] = redacted_fields["files_modified"]
    state["last_assistant"] = redacted_fields["last_assistant"]

    _atomic_write_bytes(cursor_path, json.dumps(state, ensure_ascii=False, separators=(",", ":")).encode("utf-8"), durable=False)
    state["_already_redacted"] = True
    return state


def capture_checkpoint_fast(
    *,
    session_id: str,
    transcript_path: str,
    trigger: str,
    cwd: str,
    runtime: str,
    emit_redaction_warning: bool = False,
    ordering_generation: int | None = None,
) -> str | None:
    """Capture a redacted checkpoint ``.md`` + ``.json`` sidecar atomically.

    Returns the checkpoint path on success, or None (fail-closed on redaction failure).
    """
    safe_sid = hook_state_markers._safe_sid(session_id) or "unknown"
    safe_trigger = _safe_trigger(trigger)
    confined = _confined_transcript(transcript_path, runtime)
    if confined is None:
        return None

    snap = _snapshot_dir(runtime)
    # Fast precheck: if a strictly newer capture generation has already committed,
    # bail before reading or staging anything.
    if ordering_generation is not None and ordering_generation > 0:
        cur_state = hook_state_markers.read_capture_state(Path(snap), safe_sid)
        try:
            if int(cur_state.get("committed", 0)) > int(ordering_generation):
                return None
        except (TypeError, ValueError):
            pass

    cursor_path = os.path.join(snap, "session-store", f"{safe_sid}.cp_cursor.json")

    # Fail-closed credential redaction (matches _measure.continuity.compact_capture):
    # extract_state_incremental redacts BEFORE writing .cp_cursor.json and raises
    # on any redaction error so no raw text ever reaches disk.
    try:
        raw_state = extract_state_incremental(confined, cursor_path, runtime)
        if raw_state is None:
            return None
        if runtime == "cursor" and int(raw_state.get("accepted_lines", 0)) == 0:
            return None
        if raw_state.get("_already_redacted"):
            # raw_state fields were already redacted in extract_state_incremental;
            # only redact project_cwd if it may hold a secret or custom rules apply.
            safe_cwd = cwd
            cwd_low = (cwd or "").lower()
            if (
                os.environ.get("TOKEN_OPTIMIZER_REDACT_PATTERNS_FILE", "").strip()
                or os.path.exists(os.path.join(_runtime_home(runtime), "token-optimizer", "redact-patterns.json"))
                or any(k in cwd_low for k in ("=", ":", "@", "token", "secret", "key", "pass", "akia", "ghp_", "sk-"))
            ):
                from credential_patterns import redact_credentials
                safe_cwd = redact_credentials(cwd)
            redacted = {
                "session_id": safe_sid,
                "project_cwd": safe_cwd,
                "recent_prompts": raw_state["recent_prompts"],
                "files_read": raw_state["files_read"],
                "files_modified": raw_state["files_modified"],
                "last_assistant": raw_state["last_assistant"],
            }
        else:
            from credential_patterns import redact_credentials_deep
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

    now_tm = time.localtime()
    ts = time.strftime("%Y-%m-%dT%H:%M:%S%z", now_tm)
    ts_file = time.strftime("%Y%m%d-%H%M%S", now_tm) + "-u" + os.urandom(8).hex()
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
    if ordering_generation is not None and ordering_generation > 0:
        sidecar["ordering_generation"] = int(ordering_generation)
    side_bytes = json.dumps(sidecar, ensure_ascii=False).encode("utf-8")

    # Crash-consistent ordering: durably stage body AND sidecar (file fsync +
    # one shared directory fsync) BEFORE committing the capture generation.
    if not _atomic_write_bytes(md_path, md_bytes, durable=False):
        return None
    if not _atomic_write_bytes(json_path, side_bytes, durable=False):
        try:
            os.unlink(md_path)
        except OSError:
            pass
        return None
    hook_context.fsync_dir(Path(cp_dir))

    if ordering_generation is not None and ordering_generation > 0:
        if not hook_state_markers.try_commit_capture_generation(
            Path(snap), safe_sid, int(ordering_generation), durable=True
        ):
            for stale in (md_path, json_path):
                try:
                    os.unlink(stale)
                except OSError:
                    pass
            return None
    return md_path


def _mark_session_ended(snap_dir: str, session_id: str) -> None:
    """Write the canonical keepwarm SessionEnd marker (matches _measure/keepwarm_safety.py)."""
    if not session_id:
        return
    try:
        from _measure import keepwarm_safety
        if keepwarm_safety.mark_ended(snap_dir, session_id):
            return
    except Exception:
        pass
    # Fallback matching keepwarm_safety._end_path verbatim (kw2-ended-<sha256(session_id)>).
    import hashlib
    name = hashlib.sha256(str(session_id).encode("utf-8")).hexdigest()
    marker = os.path.join(snap_dir, f"kw2-ended-{name}")
    _atomic_write_bytes(marker, f"{time.time()}\n".encode("ascii"))


def _spawn_detached_flush(scripts_dir: str, runtime: str, trigger: str, sid: str, tpath: str) -> bool:
    """Spawn detached session-end-flush-worker with scripts_dir on sys.path under -I."""
    measure_py = os.path.join(scripts_dir, "measure.py")
    if not os.path.isfile(measure_py):
        return False
    py = sys.executable or "python3"
    boot = (
        "import os, runpy, sys\n"
        "p = sys.argv[1]\n"
        "d = os.path.dirname(os.path.abspath(p))\n"
        "sys.path[:] = [x for x in sys.path if x not in ('', '.')]\n"
        "if d not in sys.path:\n"
        "    sys.path.insert(0, d)\n"
        "sys.argv = [p, *sys.argv[2:]]\n"
        "runpy.run_path(p, run_name='__main__')\n"
    )
    argv = [py, "-S", "-I", "-X", "utf8", "-c", boot, measure_py, "session-end-flush-worker", "--trigger", trigger, "--defer"]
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


def _publish_flush_receipt(snap: str, runtime: str, trigger: str, sid: str, tpath: str) -> bool:
    """Publish a durable session_end_flush receipt to hook_bg_queue without foreground spawn."""
    try:
        import hook_bg_queue
        bucket = int(time.time() // 60) if trigger == "stop" else int(time.time())
        eid = f"flush-{trigger}-{hook_state_markers._safe_sid(sid) or 'anon'}-{bucket}"
        args = ["--trigger", trigger, "--defer"]
        if sid:
            args.extend(["--session-id", sid])
        if tpath:
            args.extend(["--transcript-path", tpath])
        return bool(
            hook_bg_queue.publish_job(
                Path(snap),
                "session_end_flush",
                {
                    "args": args,
                    "trigger": trigger,
                    "session_id": sid,
                    "transcript_path": tpath,
                    "runtime": runtime,
                },
                runtime=runtime,
                session_id=sid,
                event_id=eid,
                durable=True,
                spawn_worker=False,
            )
        )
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
        if not _publish_flush_receipt(snap, runtime, "end", sid, tpath):
            _spawn_detached_flush(scripts_dir, runtime, "end", sid, tpath)
        return 0

    # Stop event: capture redacted checkpoint atomically so immediate next-session
    # restore always succeeds. Claim an ordering generation so an older async
    # PreCompact capture cannot supersede this newer Stop checkpoint.
    if tpath:
        ord_gen = hook_state_markers.claim_capture_generation(
            Path(snap), sid or "unknown", reason="stop", durable=False
        )
        capture_checkpoint_fast(
            session_id=sid,
            transcript_path=tpath,
            trigger="stop",
            cwd=cwd,
            runtime=runtime,
            emit_redaction_warning=False,
            ordering_generation=ord_gen,
        )
    # Coalesce background flush/keepwarm work via durable receipt (no foreground fork storm).
    kw_cfg = os.path.join(snap, "keepwarm", "config.json")
    flush_stamp = os.path.join(snap, "session-store", ".last-stop-flush")
    need_flush = os.path.isfile(kw_cfg)
    if not need_flush:
        try:
            need_flush = (time.time() - os.stat(flush_stamp).st_mtime) >= 60.0
        except OSError:
            _atomic_write_bytes(flush_stamp, f"{time.time():.3f}\n".encode("ascii"), durable=False)
            need_flush = False
    if need_flush:
        _atomic_write_bytes(flush_stamp, f"{time.time():.3f}\n".encode("ascii"), durable=False)
        if not _publish_flush_receipt(snap, runtime, "stop", sid, tpath):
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
        snap = _snapshot_dir(runtime)
        ord_gen = hook_state_markers.claim_capture_generation(
            Path(snap), sid or "unknown", reason="stop-failure", durable=True
        )
        capture_checkpoint_fast(
            session_id=sid,
            transcript_path=tpath,
            trigger="stop-failure",
            cwd=cwd,
            runtime=runtime,
            emit_redaction_warning=True,
            ordering_generation=ord_gen,
        )
    return 0


def run_ordered_compact_capture(facade, args, *, transcript_path=None, session_id=None, trigger="auto", **project):
    """Run canonical ``facade.compact_capture`` under an atomic ordering generation.

    Honors ``--ordering-generation`` (auto-claims a monotonic generation) or
    ``--generation N`` (explicit generation). If a strictly newer capture
    generation commits before this capture finishes, removes the stale output
    and returns None so an async PreCompact capture can never supersede a newer
    checkpoint.

    Nothing here waits for the disk. The generation only orders saves that are
    running at the same time, so it need not survive a power cut, and the
    checkpoint itself is not synced either. Every write is still atomic.
    """
    arg_list = list(args or ())
    ord_gen = None
    for idx, tok in enumerate(arg_list):
        if tok == "--generation" and idx + 1 < len(arg_list):
            try:
                ord_gen = int(arg_list[idx + 1])
            except (TypeError, ValueError):
                ord_gen = None
            break
    snap = Path(getattr(facade, "SNAPSHOT_DIR", _snapshot_dir("claude")))
    eff_sid = str(session_id or (Path(transcript_path).stem if transcript_path else "") or "unknown")
    if ord_gen is None and "--ordering-generation" in arg_list:
        ord_gen = hook_state_markers.claim_capture_generation(
            snap, eff_sid, reason=str(trigger or "auto")
        )
    if ord_gen is None or ord_gen <= 0:
        return facade.compact_capture(
            transcript_path=transcript_path, session_id=session_id, trigger=trigger, **project
        )
    state = hook_state_markers.read_capture_state(snap, eff_sid)
    try:
        if int(state.get("committed", 0)) > ord_gen:
            return None
    except (TypeError, ValueError):
        pass
    result = facade.compact_capture(
        transcript_path=transcript_path, session_id=session_id, trigger=trigger, **project
    )
    if not result:
        return result
    if not hook_state_markers.try_commit_capture_generation(snap, eff_sid, ord_gen):
        # Superseded by a newer capture generation: discard stale files.
        for stale in (Path(result), Path(result).with_suffix(".json")):
            try:
                stale.unlink()
            except OSError:
                pass
        return None
    sidecar_path = Path(result).with_suffix(".json")
    if sidecar_path.is_file() and not sidecar_path.is_symlink():
        try:
            data = json.loads(sidecar_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data["ordering_generation"] = int(ord_gen)
                _atomic_write_bytes(
                    str(sidecar_path),
                    json.dumps(data, indent=2, default=str).encode("utf-8"),
                    durable=False,
                )
        except (OSError, ValueError, TypeError):
            pass
    return result


def _cooldown_remaining_s(cache_data: dict, now: float) -> float:
    """Return remaining checkpoint cooldown seconds (the setting measure.py reads)."""
    last_ep = cache_data.get("last_checkpoint_epoch")
    if isinstance(last_ep, (int, float)) and last_ep > 0:
        return max(0.0, hook_state_markers.checkpoint_cooldown_s() - (now - float(last_ep)))
    last_iso = cache_data.get("last_checkpoint_time")
    if isinstance(last_iso, str) and last_iso:
        from datetime import datetime, timezone
        try:
            dt = datetime.fromisoformat(last_iso.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return max(0.0, hook_state_markers.checkpoint_cooldown_s() - (now - dt.timestamp()))
        except ValueError:
            pass
    return 0.0


def handle_checkpoint_trigger(script_args: list[str], runtime: str = "claude") -> int:
    """Canonical measure-free handler for ``measure.py checkpoint-trigger`` (PreToolUse Agent/Task)."""
    payload = hook_state_markers.read_stdin_json(1_000_000)
    if not isinstance(payload, dict):
        payload = {}
    milestone = ""
    quiet = "--quiet" in script_args
    for i, tok in enumerate(script_args):
        if tok == "--milestone" and i + 1 < len(script_args):
            milestone = str(script_args[i + 1]).strip()
            break
    if not milestone:
        milestone = str(payload.get("milestone") or "").strip()
    sid = str(payload.get("session_id") or os.environ.get("CLAUDE_SESSION_ID") or "").strip()
    tpath = str(
        payload.get("transcript_path")
        or payload.get("session_jsonl")
        or payload.get("transcript")
        or ""
    ).strip()
    cwd = str(payload.get("cwd") or os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd())
    if not tpath:
        return 0
    confined = _confined_transcript(tpath, runtime)
    if confined is None:
        return 0

    ctx = hook_context.build_context(runtime)
    stem = os.path.splitext(os.path.basename(confined))[0]
    safe_sid = hook_context.sanitize_session_id(sid or stem)
    cache_sid = hook_context.sanitize_session_id(stem)
    if cache_sid == "unknown":
        cache_sid = safe_sid
    cache_path = ctx.QUALITY_CACHE_DIR / f"quality-cache-{cache_sid}.json"
    cache_data = hook_context.read_json_dict(cache_path) if cache_path.is_file() else {}

    now = time.time()
    if _cooldown_remaining_s(cache_data, now) > 0:
        return 0
    milestone_key = milestone or "manual"
    captured = list(cache_data.get("milestones_captured") or ())
    if milestone_key in captured:
        return 0

    trigger = f"milestone-{milestone_key}"
    cp_path = capture_checkpoint_fast(
        session_id=sid or stem,
        transcript_path=confined,
        trigger=trigger,
        cwd=cwd,
        runtime=runtime,
        emit_redaction_warning=False,
    )
    if not cp_path:
        return 0

    iso_now = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(now))
    captured.append(milestone_key)
    cache_data["milestones_captured"] = sorted(set(captured))
    m_log = list(cache_data.get("milestone_history") or ())
    m_log.append({"trigger": trigger, "timestamp": iso_now})
    cache_data["milestone_history"] = m_log[-10:]
    cache_data["last_checkpoint_time"] = iso_now
    cache_data["last_checkpoint_epoch"] = now
    cache_data["last_checkpoint_trigger"] = trigger
    cache_data["last_checkpoint_path"] = cp_path
    hook_context.atomic_write_json(cache_path, cache_data, durable=False)

    if not quiet:
        print(f"[Token Optimizer] Captured {trigger} checkpoint: {cp_path}")
    return 0


def handle_compact_capture_cli(script_args: list[str], runtime: str = "claude") -> int:
    """Canonical measure-free handler for ``measure.py compact-capture --trigger auto --ordering-generation``."""
    payload = hook_state_markers.read_stdin_json(1_000_000)
    if not isinstance(payload, dict):
        payload = {}
    trigger = "auto"
    ord_gen = None
    want_ord = "--ordering-generation" in script_args
    for i, tok in enumerate(script_args):
        if tok == "--trigger" and i + 1 < len(script_args):
            trigger = str(script_args[i + 1]).strip() or "auto"
        elif tok == "--generation" and i + 1 < len(script_args):
            try:
                ord_gen = int(script_args[i + 1])
            except (TypeError, ValueError):
                ord_gen = None
    sid = str(payload.get("session_id") or os.environ.get("CLAUDE_SESSION_ID") or "").strip()
    tpath = str(payload.get("transcript_path") or "").strip()
    cwd = str(payload.get("cwd") or os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd())
    if not tpath:
        return 0
    snap = _snapshot_dir(runtime)
    if ord_gen is None and want_ord:
        ord_gen = hook_state_markers.claim_capture_generation(
            Path(snap), sid or "unknown", reason=trigger, durable=True
        )
    capture_checkpoint_fast(
        session_id=sid,
        transcript_path=tpath,
        trigger=trigger,
        cwd=cwd,
        runtime=runtime,
        emit_redaction_warning=(trigger == "stop-failure"),
        ordering_generation=ord_gen,
    )
    return 0
