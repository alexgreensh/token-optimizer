"""Opt in immutable MCP tools by exact name in Hermes and Cowork.

TOKEN_OPTIMIZER_IMMUTABLE_MCP_TOOLS is a comma-separated list. No globs:
one server can expose both versioned documents and mutable actions.
"""
import os


def immutable(name):
    configured = os.environ.get("TOKEN_OPTIMIZER_IMMUTABLE_MCP_TOOLS", "")
    return (isinstance(name, str) and name.startswith("mcp__") and len(configured) <= 8192
            and any(name == item.strip() for item in configured.split(",")))


def eligible(name):
    if not immutable(name):
        return False
    from refetch_fingerprint import is_archive_exempt, is_live_state_tool
    from recovery_output import is_recovery_tool
    return not (is_recovery_tool(name) or is_archive_exempt(name)
                or is_live_state_tool(name, refresh=True))


def hermes_recovery(payload):
    """Only a proven loop for an opted-in tool can redirect. Never book denial credit."""
    name = payload["tool_name"]
    args = payload.get("tool_input")
    session = payload.get("session_id")
    if not isinstance(args, dict) or not session or not eligible(name):
        return None
    from refetch_fingerprint import archive_session, recovery_command, tool_fingerprint
    from refetch_guard import _lookup_archived

    key, _ = _lookup_archived(session, name, tool_fingerprint(name, args))
    if key:
        command = recovery_command(key, archive_session(session, "hermes"), "hermes",
                                   "--start 1536 --chars 1200")
        if command:
            return f"Identical results twice. Saved window (omit range for full):\n    {command}"
    return None


def cowork_result():
    """Cowork has no MCP denial hook. Offer recovery only on immutable results."""
    if not os.environ.get("TOKEN_OPTIMIZER_IMMUTABLE_MCP_TOOLS"):
        return
    import hook_io
    if not hook_io._dispatched and hook_io.prepare_holdout("posttooluse_runner"):
        return
    payload = hook_io.read_stdin_hook_input(5_242_880 + 262_144)
    if not payload or not eligible(payload.get("tool_name")):
        return
    import archive_result
    archive_result.read_stdin_hook_input = lambda *args, **kwargs: payload
    archive_result.archive_result(quiet=True)


if __name__ == "__main__":
    try:
        cowork_result()
    except Exception:
        pass  # Preserve the host response if the archive is unavailable.
