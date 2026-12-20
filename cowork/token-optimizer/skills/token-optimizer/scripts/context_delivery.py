"""Project and delivery boundaries shared by the runners and continuity engine."""
from pathlib import Path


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


def work_paths(sidecar):
    for key in ("modified_files", "recent_reads"):
        items = sidecar.get(key)
        if isinstance(items, list):
            for item in items:
                path = item.get("path") if isinstance(item, dict) else item
                if isinstance(path, str) and path:
                    yield path


def can_restore(m, sidecar, cwd, session_id):
    """Unstructured Markdown cannot be safely filtered once projects mix."""
    if sidecar.get("session_id", session_id) != session_id:
        return False
    if cwd is None:
        # Manual exact-session calls can open historical pathless saves. Hook
        # callers pass an empty string for missing host scope.
        return not sidecar.get("project_cwd") and not any(work_paths(sidecar))
    return (project_directory(m, cwd) and m._checkpoint_in_project(sidecar, cwd)
            and not m._checkpoint_has_cross_project_path(sidecar, cwd))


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
    if not block or m._resume_block_already_injected(block, receiver):
        return ""
    if receiver and receiver != "unknown":
        claim_hint(m, receiver, prior, False)
        if scoped is sidecar and sidecar.get("session_id", prior) == prior:
            m._log_resume_lean_savings(prior, block, receiver_session_id=receiver,
                                       checkpoint=checkpoint, cwd=cwd)
    return block
