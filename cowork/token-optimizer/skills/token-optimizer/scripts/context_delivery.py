"""Project and delivery boundaries shared by the runners and continuity engine.

Durable per-session state machines owned here (under ``QUALITY_CACHE_DIR``):
1. Launch project pin (``session-project-<safe_sid>.json``):
   States: UNBOUND -> PINNED(project_cwd) [immutable/write-once] | INVALID (fail closed).
   Invariant: once bound to the session's launch directory, a later tool-shell
   ``cd`` in ``payload["cwd"]`` can never hijack the session's project.
2. Unsolicited hint opening window (``hint-window-<safe_sid>.json``):
   States: ABSENT -> OPEN(epoch, prompts_seen < W) -> CLOSED(epoch, W) | CORRUPT (fail closed).
   Reset transition: ``reopen_hint_window`` on /clear or compaction advances
   ``epoch`` monotonically (never backwards) and sets ``prompts_seen = 0``.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

_TRANSCRIPT_HEAD_LINES = 32
_TRANSCRIPT_HEAD_BYTES = 65536
_TRANSCRIPT_TAIL_BYTES = 131072
_DEFAULT_HINT_WINDOW = 2
_MAX_HINT_WINDOW = 5


def stop_transcript(m, session_id, cwd):
    """Resolve an ID-only Stop inside the host project, without a newest-file guess."""
    if not session_id or m.sanitize_session_id(session_id) != session_id or session_id == "unknown":
        return None
    # A standalone marketplace plugin can receive only CLAUDE_PLUGIN_ROOT.
    # Select its transcript format without changing the runtime's storage root.
    plugin = Path(__file__).resolve().parents[3]
    if (plugin / ".codex-plugin/plugin.json").is_file() and not (plugin / ".claude-plugin/plugin.json").exists():
        path = m.codex_session.find_session_jsonl_exact(session_id)
        if not path:
            return None
        path = m._confine_transcript_path(path)
        if path:
            import json
            try:
                with path.open("rb") as stream:
                    first = json.loads(stream.readline(65536))
                meta = first.get("payload") or {}
                if (first.get("type") == "session_meta" and meta.get("id") == session_id
                        and meta.get("cwd") and Path(meta["cwd"]).resolve() == Path(cwd).resolve()):
                    return path
            except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
                pass
        return None
    project = m._encode_project_dir_name(Path(cwd))
    return m._confine_transcript_path(m.CLAUDE_DIR / "projects" / project / (session_id + ".jsonl"))


def _safe_sid(m, session_id):
    if not session_id:
        return None
    safe = m.sanitize_session_id(str(session_id))
    return safe if safe and safe != "unknown" else None


def _session_project_path(m, safe_sid):
    return m.QUALITY_CACHE_DIR / f"session-project-{safe_sid}.json"


def _read_session_project(m, safe_sid):
    path = _session_project_path(m, safe_sid)
    try:
        if path.is_symlink() or not path.is_file():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
        proj = data.get("project_cwd")
        if project_directory(m, proj):
            return str(proj)
    except (OSError, ValueError, TypeError):
        pass
    return None


def _pin_session_project(m, safe_sid, project_cwd, source):
    """Write-once atomic publish of the session's launch project directory.

    Uses unique temp + atomic hard-link on POSIX so a concurrent writer wins
    cleanly without overwriting and readers never observe a partial file.
    """
    if not safe_sid or not project_directory(m, project_cwd):
        return str(project_cwd or "")
    target = _session_project_path(m, safe_sid)
    existing = _read_session_project(m, safe_sid)
    if existing:
        return existing
    payload = json.dumps({
        "version": 1,
        "session_id": safe_sid,
        "project_cwd": str(project_cwd),
        "source": str(source or "payload"),
    })
    tmp = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.parent / f".session-project-{safe_sid}-{os.getpid()}-{os.urandom(4).hex()}.tmp"
        fd = os.open(str(tmp), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
        except Exception:
            try:
                os.close(fd)
            except OSError:
                pass
            raise
        try:
            os.link(str(tmp), str(target))
        except FileExistsError:
            winner = _read_session_project(m, safe_sid)
            if winner:
                return winner
        except (OSError, NotImplementedError):
            if not target.exists():
                os.replace(str(tmp), str(target))
                tmp = None
            else:
                winner = _read_session_project(m, safe_sid)
                if winner:
                    return winner
    except OSError:
        return str(project_cwd)
    finally:
        if tmp is not None:
            try:
                tmp.unlink()
            except OSError:
                pass
    return _read_session_project(m, safe_sid) or str(project_cwd)


def _match_encoded_project_dir(m, candidate_cwd, encoded_dir):
    """Return candidate_cwd (or its ancestor) matching Claude's encoded project dir, or ''."""
    if not encoded_dir or not project_directory(m, candidate_cwd):
        return ""
    norm_encoded = re.sub(r"[^A-Za-z0-9-]", "-", str(encoded_dir))

    def _matches(path_str):
        enc = m._encode_project_dir_name(path_str)
        return enc == encoded_dir or enc == norm_encoded

    raw = str(candidate_cwd)
    if _matches(raw):
        return raw
    candidates = []
    try:
        resolved = str(Path(raw).resolve())
        if resolved != raw and project_directory(m, resolved):
            if _matches(resolved):
                return resolved
            candidates.append(Path(resolved))
    except (OSError, RuntimeError, ValueError):
        pass
    candidates.append(Path(raw))
    for base in candidates:
        for parent in list(base.parents)[:6]:
            if not project_directory(m, parent):
                break
            if _matches(str(parent)):
                return str(parent)
    return ""


def _transcript_launch_project(m, confined_path):
    """Extract (launch_cwd, encoded_dir) from the head of a confined transcript.

    O(1) bounded read (first 32 lines / 64 KB). Never raises.
    """
    is_codex = m._use_codex_session_adapter(confined_path)
    encoded_dir = None
    if not is_codex:
        try:
            projects_root = (m.CLAUDE_DIR / "projects").resolve()
            rel = confined_path.resolve().relative_to(projects_root)
            if len(rel.parts) >= 2:
                encoded_dir = rel.parts[0]
        except (OSError, ValueError, RuntimeError):
            encoded_dir = None

    launch_cwd = None
    first_head_cwd = None
    try:
        read_bytes = 0
        with confined_path.open("r", encoding="utf-8", errors="replace") as fh:
            for idx, line in enumerate(fh):
                if idx >= _TRANSCRIPT_HEAD_LINES or read_bytes > _TRANSCRIPT_HEAD_BYTES:
                    break
                read_bytes += len(line)
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(rec, dict):
                    continue
                if is_codex:
                    if rec.get("type") == "session_meta":
                        meta = rec.get("payload") or {}
                        cand = meta.get("cwd") if isinstance(meta, dict) else None
                        if project_directory(m, cand):
                            launch_cwd = str(cand)
                        break
                else:
                    cand = rec.get("cwd")
                    if project_directory(m, cand):
                        if first_head_cwd is None:
                            first_head_cwd = str(cand)
                        if not encoded_dir:
                            launch_cwd = str(cand)
                            break
                        matched = _match_encoded_project_dir(m, cand, encoded_dir)
                        if matched:
                            launch_cwd = matched
                            break
    except OSError:
        pass
    if launch_cwd is None and first_head_cwd is not None:
        launch_cwd = first_head_cwd
    return launch_cwd, encoded_dir


def hook_directory(m, cwd, session_id=None, *, transcript_path=None, pin=True):
    """Resolve the session's OWN launch project directory (fail closed).

    Never lets a later agent tool-shell ``cd`` in ``payload["cwd"]`` override
    the session's launch directory (from the transcript head or write-once pin).
    When ``pin=False``, reads any existing pin or transcript launch directory
    without committing a new write-once pin file.
    """
    payload = vars(m).get("hook_input")
    if isinstance(payload, dict) and (not cwd or payload.get("transcript_path")):
        cwd = payload.get("cwd") or ""
    tpath = transcript_path or (payload.get("transcript_path") if isinstance(payload, dict) else None)
    if not cwd and session_id and m.detect_runtime() == "hermes":
        cwd = hermes_directory(m, session_id)

    safe_sid = _safe_sid(m, session_id)

    # Fast path: if this session already pinned its launch project and either
    # a non-empty cwd or a transcript is present, reuse the immutable pin
    # without reopening the transcript.
    if safe_sid and (cwd or tpath):
        pinned = _read_session_project(m, safe_sid)
        if pinned:
            return pinned

    # Authoritative transcript launch project (Codex session_meta.cwd or Claude
    # first record cwd / encoded project dir).
    if tpath:
        confined = m._confine_transcript_path(tpath)
        if confined is not None:
            launch_cwd, encoded_dir = _transcript_launch_project(m, confined)
            if launch_cwd:
                return _pin_session_project(m, safe_sid, launch_cwd, "transcript") if pin else launch_cwd
            if encoded_dir:
                matched = _match_encoded_project_dir(m, cwd, encoded_dir)
                if matched:
                    return _pin_session_project(m, safe_sid, matched, "payload") if pin else matched
                # Payload cwd contradicts the transcript's own project dir: fail closed.
                return ""

    if pin and safe_sid and project_directory(m, cwd):
        source = "hermes" if m.detect_runtime() == "hermes" else "payload"
        return _pin_session_project(m, safe_sid, cwd, source)
    return cwd


def _hint_window_limit(m):
    try:
        raw = m._int_env("TOKEN_OPTIMIZER_UNSOLICITED_HINT_WINDOW", _DEFAULT_HINT_WINDOW)
    except Exception:
        raw = _DEFAULT_HINT_WINDOW
    return max(1, min(_MAX_HINT_WINDOW, int(raw)))


def _hint_window_path(m, safe_sid):
    return m.QUALITY_CACHE_DIR / f"hint-window-{safe_sid}.json"


def _write_hint_window_atomic(path, epoch, prompts_seen):
    tmp = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.parent / f".{path.name}-{os.getpid()}-{os.urandom(4).hex()}.tmp"
        fd = os.open(str(tmp), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(json.dumps({
                    "version": 1,
                    "epoch": int(epoch),
                    "prompts_seen": int(prompts_seen),
                }))
        except Exception:
            try:
                os.close(fd)
            except OSError:
                pass
            raise
        os.replace(str(tmp), str(path))
        tmp = None
    except OSError:
        pass
    finally:
        if tmp is not None:
            try:
                tmp.unlink()
            except OSError:
                pass


def _read_hint_window(path):
    """Return ('absent', 0, 0), ('ok', epoch, prompts_seen), or ('corrupt', 0, 0)."""
    try:
        if path.is_symlink():
            return "corrupt", 0, 0
        if not path.exists():
            return "absent", 0, 0
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return "corrupt", 0, 0
        epoch = data.get("epoch")
        seen = data.get("prompts_seen")
        if (isinstance(epoch, bool) or isinstance(seen, bool)
                or not isinstance(epoch, int) or not isinstance(seen, int)
                or epoch < 0 or seen < 0):
            return "corrupt", 0, 0
        return "ok", epoch, seen
    except (OSError, ValueError, TypeError):
        return "corrupt", 0, 0


def _transcript_user_turns_since_compact(m, confined_path):
    """Count real user prompts since the last compaction boundary in the tail.

    Bounded to the last 128 KB so cold-start mid-session detection is O(1).
    Excludes tool_result-only user records and harness notifications.
    """
    is_codex = m._use_codex_session_adapter(confined_path)
    try:
        size = confined_path.stat().st_size
        start = max(0, size - _TRANSCRIPT_TAIL_BYTES)
        with confined_path.open("rb") as fh:
            fh.seek(start)
            raw = fh.read(_TRANSCRIPT_TAIL_BYTES)
    except OSError:
        return 0
    lines = raw.decode("utf-8", errors="replace").splitlines()
    if start > 0 and lines:
        lines = lines[1:]
    turns = 0
    harness = getattr(m, "_HARNESS_TASK_PREFIXES", ())
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        if is_codex:
            rtype = rec.get("type")
            payload = rec.get("payload") if isinstance(rec.get("payload"), dict) else {}
            ptype = payload.get("type")
            if rtype == "compacted" or (rtype == "event_msg" and ptype in (
                    "context_compacted", "compaction", "compact_boundary")):
                turns = 0
            elif rtype == "event_msg" and ptype == "user_message":
                msg = str(payload.get("message") or "").strip()
                if msg and not (harness and msg.startswith(harness)):
                    turns += 1
        else:
            if rec.get("isSidechain"):
                continue
            rtype = rec.get("type")
            if (rtype == "system" and rec.get("subtype") in ("compact_boundary", "microcompact_boundary")) or rec.get("isCompactSummary") is True:
                turns = 0
            elif rtype == "user":
                msg = rec.get("message")
                content = msg.get("content") if isinstance(msg, dict) else None
                text = ""
                if isinstance(content, str):
                    text = content.strip()
                elif isinstance(content, list):
                    parts = [
                        str(b.get("text") or "").strip()
                        for b in content
                        if isinstance(b, dict) and b.get("type") == "text"
                    ]
                    text = " ".join(p for p in parts if p).strip()
                while text.startswith("<system-reminder>"):
                    end = text.find("</system-reminder>")
                    text = "" if end < 0 else text[end + len("</system-reminder>"):].strip()
                if text and not (harness and text.startswith(harness)):
                    turns += 1
    return turns


def unasked_hints_enabled():
    """Whether a prompt may bring notes about an earlier session nobody asked for.

    Default OFF: over 30 real days about 4 in 100 such notes gave the model a file name
    it would not have had, and all of them were paid for on every later request. Asking
    for earlier work ("continue the last session") does not need this switch.
    """
    try:
        from plugin_env import is_v5_flag_enabled
        return is_v5_flag_enabled("v5_prior_session_hints", "TOKEN_OPTIMIZER_PRIOR_SESSION_HINTS", default=False)
    except Exception:
        return False


def consume_hint_window(m, session_id, *, resume=False, transcript_path=None):
    """Advance and check the per-session opening window for unsolicited hints.

    Returns True when this turn may evaluate unsolicited hints, False when
    closed. Explicit resume requests bypass the gate (always True) while still
    advancing the turn counter so later unsolicited turns know the session is
    active. Corrupt state fails closed for unsolicited hints.
    """
    safe_sid = _safe_sid(m, session_id)
    if not safe_sid:
        return bool(resume)
    window = _hint_window_limit(m)
    path = _hint_window_path(m, safe_sid)
    state, epoch, seen = _read_hint_window(path)
    if state == "corrupt":
        return bool(resume)
    if state == "absent":
        payload = vars(m).get("hook_input")
        tpath = transcript_path or (payload.get("transcript_path") if isinstance(payload, dict) else None)
        if tpath:
            confined = m._confine_transcript_path(tpath)
            if confined is not None:
                prior_turns = _transcript_user_turns_since_compact(m, confined)
                if prior_turns > window:
                    _write_hint_window_atomic(path, 0, window)
                    return bool(resume)
    if seen >= window:
        return bool(resume)
    _write_hint_window_atomic(path, epoch, min(window, seen + 1))
    return True


# Wording that can only mean another session. Every other cue ("continue with
# the next one", "where we left off") means this session once it has its own work.
_OTHER_SESSION = re.compile(
    r"(?<!\w)(?:(?:last|previous|prior|earlier) session|last time we|yesterday we|"
    r"[úu]ltima sess[ãa]o|sess[ãa]o anterior|da [úu]ltima vez|ontem a gente)(?!\w)", re.IGNORECASE)
# Host records that exist only after the session has done something. Quoted
# copies inside message text have escaped quotes, so they cannot match.
_WORK_RECORD = re.compile(
    rb'"(?:tool_use|function_call|custom_tool_call|compact_boundary|microcompact_boundary|'
    rb'context_compacted|compacted)"|"isCompactSummary"\s*:\s*true')


def names_other_session(text):
    return bool(_OTHER_SESSION.search(str(text or "")))


def has_own_work(m, session_id, transcript_path=None):
    """True when this session already has work that "continue" would refer to.

    Unknown counts as False, so a request in a fresh session still resumes.
    """
    safe_sid = _safe_sid(m, session_id)
    window = _hint_window_limit(m)
    if safe_sid:
        state, _, seen = _read_hint_window(_hint_window_path(m, safe_sid))
        if state == "ok" and seen >= window:
            return True
    payload = vars(m).get("hook_input")
    tpath = transcript_path or (payload.get("transcript_path") if isinstance(payload, dict) else None)
    confined = m._confine_transcript_path(tpath) if tpath else None
    if confined is None:
        return False
    try:
        size = confined.stat().st_size
        with confined.open("rb") as fh:
            fh.seek(max(0, size - _TRANSCRIPT_TAIL_BYTES))
            if _WORK_RECORD.search(fh.read(_TRANSCRIPT_TAIL_BYTES)):
                return True
    except OSError:
        return False
    return _transcript_user_turns_since_compact(m, confined) > window


def reopen_hint_window(m, session_id):
    """Re-open the unsolicited hint window after /clear or compaction.

    Advances the monotonic ``epoch`` counter and resets ``prompts_seen`` to 0.
    Never raises.
    """
    try:
        safe_sid = _safe_sid(m, session_id)
        if not safe_sid:
            return
        path = _hint_window_path(m, safe_sid)
        state, epoch, _ = _read_hint_window(path)
        if state == "ok":
            next_epoch = epoch + 1
        elif state == "corrupt":
            # Heal above any prior small counter so epoch never rolls back.
            import time
            next_epoch = max(1, int(time.time()))
        else:
            next_epoch = 1
        _write_hint_window_atomic(path, next_epoch, 0)
    except Exception:
        pass


def hermes_directory(m, session_id):
    """The bridge knows the ID. Read its live row without the collector's 250ms wait."""
    import hermes_state
    try:
        uri = hermes_state.state_db_path().resolve(strict=True).as_uri() + "?mode=ro"
        conn = m.sqlite3.connect(uri, uri=True, timeout=0)
        try:
            row = conn.execute("SELECT cwd FROM sessions WHERE id = ?", (session_id,)).fetchone()
            return (row[0] if row else "") or ""
        finally:
            conn.close()
    except (OSError, RuntimeError, ValueError, m.sqlite3.Error):
        return ""


def advisory_output(m, captured):
    """Keep plain-text advice and JSON notices together on the UI channel."""
    payload = m._collapse_hook_stdout(captured) or {}
    context = payload.pop("hookSpecificOutput", {}).get("additionalContext")
    if context:
        payload["systemMessage"] = "\n".join(filter(None, (payload.get("systemMessage"), context)))
    return m.json.dumps(payload) if payload else ""


def _work_items(sidecar):
    for key in ("modified_files", "recent_reads"):
        items = sidecar.get(key)
        if isinstance(items, list):
            for item in items:
                path = item.get("path") if isinstance(item, dict) else item
                if isinstance(path, str) and path:
                    yield key, path


def work_paths(sidecar):
    return (path for _, path in _work_items(sidecar))


def external_work_paths(m, sidecar, cwd):
    roots = m._cwd_roots(cwd)
    for key, path in _work_items(sidecar):
        if ".." in path.replace("\\", "/").split("/") or (
                m._is_absolute_path(path) and not m._path_under_cwd(path, cwd, roots=roots)):
            yield key, path


def restore_scope(m, sidecar, cwd, session_id):
    """Return eligibility and external paths to withhold from this exact-session save."""
    if sidecar.get("session_id", session_id) != session_id:
        return False, ()
    if cwd is None:
        # Manual exact-session calls can open historical pathless saves. Hook
        # callers pass an empty string for missing host scope.
        return not sidecar.get("project_cwd") and not any(work_paths(sidecar)), ()
    if not project_directory(m, cwd) or not m._checkpoint_in_project(sidecar, cwd):
        return False, ()
    # A save that names this project as its owner stays usable when the session
    # also wrote outside it (a plan in ~/.claude/plans). Rejecting it restored
    # nothing, or an older save's finished task. A legacy save with no owner
    # still needs unanimous path evidence.
    external = {path for _, path in external_work_paths(m, sidecar, cwd)}
    if external and not sidecar.get("project_cwd"):
        return False, ()
    return True, sorted(external, key=len, reverse=True)


def restore_source(m, receiver):
    """Look up the project and clear markers under the receiver before switching IDs."""
    payload = vars(m).get("hook_input")
    if isinstance(payload, dict) and payload.get("restore_session_id") and m.detect_runtime() == "hermes":
        return payload["restore_session_id"]
    return receiver


# A full path counts as just one topic token. Recognize it separately, even
# inside quotes, a Markdown link or a command argument. Ignore URL separators.
_PATH_START = re.compile(r"(?<![\w./])(?:[A-Za-z]:/|/|\.\./)(?=\S)")


def foreign_reference(m, text, cwd, roots):
    value = str(text).replace("\\", "/")
    for match in _PATH_START.finditer(value):
        start = match.start()
        if start and value.startswith("://", start - 1) and not value.startswith("///", start):
            continue
        path = value[start:]
        if path.startswith("../") or not m._path_under_cwd(path, cwd, roots=roots):
            return True
    return False


def scoped_decisions(m, decisions, sidecar, cwd, keep_tokens):
    if not isinstance(decisions, (list, tuple)):
        return [], 0
    if not m._checkpoint_has_cross_project_path(sidecar, cwd):
        return decisions, 0
    roots = m._cwd_roots(cwd)
    kept = [d for d in decisions if not foreign_reference(m, d, cwd, roots)
            and (keep_tokens is None or m._keep_recovered_item(d, keep_tokens))]
    return kept, len(decisions) - len(kept)


def scoped_body(m, body, cwd, external):
    """Keep the owner's latest state while withholding out-of-project references."""
    # Keep the actual instruction even when it refers to a file that was
    # read outside the project. Use captured paths so spaces are unambiguous.
    for path in external:
        if path.strip("/\\"):
            body = body.replace(path, "[external path omitted]")
    roots = m._cwd_roots(cwd)
    lines = body.splitlines()
    kept = [line for line in lines if not foreign_reference(m, line, cwd, roots)]
    if len(kept) < len(lines):
        kept.append(f"- Omitted (scoped to current project): {len(lines) - len(kept)} line(s)")
    return "\n".join(kept)


def named_checkpoints(m, checkpoints, prefix):
    """Only one distinct session may own a prefix. Multiple saves are fine."""
    matches = []
    owner = None
    for cp in checkpoints:
        sid = m._checkpoint_session(cp["filename"])
        if sid.lower().startswith(prefix):
            if owner is not None and owner != sid:
                return None
            owner = sid
            matches.append(cp)
    return matches


def project_directory(m, cwd):
    if not isinstance(cwd, (str, Path)) or not m._is_absolute_path(cwd):
        return False
    path = str(cwd).replace("\\", "/").rstrip("/")
    return bool(path and not path.endswith(":") and not {".", ".."}.intersection(path.split("/"))
                and "\x00" not in path and Path(cwd) != m.HOME)


def scoped_prose(m, sidecar, cwd):
    # Without a single project, a free-form continuation, branch or question
    # has no owner. Keep only the fields with per-item filtering.
    if not m._checkpoint_has_cross_project_path(sidecar, cwd):
        return sidecar
    return {key: sidecar[key] for key in ("modified_files", "recent_reads", "decisions")
            if key in sidecar}


def claim_hint(m, receiver, prior, teaser):
    # Reuse the atomic run-once markers so compact and clear rearm every tier.
    full = f"hint:full:{prior}"
    if teaser:
        path = m._once_per_session_marker(m._resume_dedup_tag(full), receiver)
        if path is None or path.exists():
            return False
    key = f"hint:teaser:{prior}" if teaser else full
    if m._resume_block_already_injected(key, receiver):
        return False
    # A concurrent full hint may have won while we claimed the teaser.
    return not teaser or not path.exists()


def resume(m, checkpoint, sidecar, prompt, cwd, receiver, footer):
    """Use the selected bytes even if a newer checkpoint arrives mid-prompt."""
    prior = m._checkpoint_session(checkpoint["filename"])
    scoped = scoped_prose(m, sidecar, cwd)
    if not scoped:
        return ""
    block = m.build_lean_resume_context(
        prior, prompt_text=prompt, cwd=cwd, footer_mode=footer, approved=(checkpoint, scoped))
    # The final line is advice about confidence, not recovered data.
    data, _, _footer = block.rpartition("\n")
    if not data or m._resume_block_already_injected(f"{prior}\n{data}", receiver):
        return ""
    if receiver and receiver != "unknown":
        claim_hint(m, receiver, prior, False)
        if scoped is sidecar and sidecar.get("session_id", prior) == prior:
            m._log_resume_lean_savings(prior, block, receiver_session_id=receiver,
                                       checkpoint=checkpoint, cwd=cwd)
    return block
