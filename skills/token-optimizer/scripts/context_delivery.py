"""Project and delivery boundaries shared by the runners and continuity engine."""
import re
from pathlib import Path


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


def hook_directory(m, cwd, session_id=None):
    """Old CLI dispatchers inferred cwd from transcript storage. Only trust host data."""
    payload = vars(m).get("hook_input")
    if isinstance(payload, dict) and (not cwd or payload.get("transcript_path")):
        cwd = payload.get("cwd") or ""
    if not cwd and session_id and m.detect_runtime() == "hermes":
        return hermes_directory(m, session_id)
    return cwd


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
    """Return eligibility and external reads to withhold from this exact-session save."""
    if sidecar.get("session_id", session_id) != session_id:
        return False, ()
    if cwd is None:
        # Manual exact-session calls can open historical pathless saves. Hook
        # callers pass an empty string for missing host scope.
        return not sidecar.get("project_cwd") and not any(work_paths(sidecar)), ()
    if not project_directory(m, cwd) or not m._checkpoint_in_project(sidecar, cwd):
        return False, ()
    # A legacy save with no owner needs unanimous path evidence. Foreign
    # writes still make the ownership of free-form work ambiguous.
    external = set()
    for key, path in external_work_paths(m, sidecar, cwd):
        if key != "recent_reads" or not sidecar.get("project_cwd"):
            return False, ()
        external.add(path)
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
