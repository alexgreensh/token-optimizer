"""Token Optimizer - CLAUDE.md managed block injection.

Injects and removes auto-generated advice blocks between managed markers.
Blocks are bounded by <!-- TOKEN_OPTIMIZER:{SECTION} --> markers and include
a 48h staleness TTL to prevent serving zombie advice.
"""

import re
import stat
import sys
from datetime import datetime
from pathlib import Path


def _read(filepath):
    try:
        return filepath.read_bytes().decode("utf-8")
    except FileNotFoundError:
        return None


def _write_atomic(filepath, content, original):
    """Reject changes by editors outside the lease, including new files."""
    from codex_io import atomic_write
    mode = stat.S_IMODE(filepath.stat().st_mode) if original is not None else 0o600
    atomic_write(filepath, content, mode=mode, before_replace=lambda: _read(filepath) == original)
    if _read(filepath) != content:
        raise OSError("instruction file write could not be verified")


_MARKER_OPEN = "<!-- TOKEN_OPTIMIZER:{section} -->"
_MARKER_CLOSE = "<!-- /TOKEN_OPTIMIZER:{section} -->"
_TIMESTAMP_PATTERN = re.compile(r"updated (\d{4}-\d{2}-\d{2}T\d{2}:\d{2})")
DEFAULT_MAX_AGE_HOURS = 48


def _version(value):
    if isinstance(value, str) and re.fullmatch(r"\d+\.\d+\.\d+", value):
        return tuple(map(int, value.split(".")))
    return (0, 0, 0)


def _routing_text(body):
    # Offset the version in the existing comment by omitting redundant
    # attribution and shortening the command label in generated advice.
    header = "## Model & Effort Routing (by Token Optimizer)\n"
    if body.startswith(header):
        body = "## Model & Effort Routing\n" + body[len(header):]
        body = body.replace("\n- For a specific task, run: ", "\n- Task advice: ")
    return body


def _keep_routing(old_body, content, version):
    body, _, stamp = old_body.replace("\r\n", "\n").strip("\n").rpartition("\n")
    match = re.fullmatch(r"<!-- updated \d{4}-\d\d-\d\dT\d\d:\d\d(?: v(\S+))? -->", stamp)
    # Unknown metadata may be a newer format. Never downgrade it.
    if not match or not any(_version(version)):
        return True
    previous = match.group(1)
    if previous and (not any(_version(previous)) or _version(previous) > _version(version)):
        return True
    return _routing_text(body) == content


def inject_managed_block(filepath, section, content, dry_run=False, timestamp=None, *, writer_version=None):
    """Return the proposed or committed diff. Unchanged routing needs one read."""
    filepath = Path(filepath)
    marker_open = _MARKER_OPEN.format(section=section)
    marker_close = _MARKER_CLOSE.format(section=section)
    routing = section == "MODEL_ROUTING"
    version = writer_version or getattr(sys.modules.get("measure"), "TOKEN_OPTIMIZER_VERSION", "0.0.0")
    if routing:
        content = _routing_text(content)
    unchanged = {"action": "unchanged", "diff": "", "filepath": str(filepath)}

    def plan(original):
        text = original or ""
        start = text.find(marker_open)
        end = text.find(marker_close)
        if routing and (text.count(marker_open) != text.count(marker_close)
                        or text.count(marker_open) > 1 or end < start):
            raise ValueError("ambiguous routing markers")
        exists = 0 <= start < end
        if exists and routing and _keep_routing(
                text[start + len(marker_open):end], content, version):
            return unchanged, None
        stamp = timestamp or datetime.now().strftime("%Y-%m-%dT%H:%M")
        if routing and any(_version(version)):
            stamp += f" v{version}"
        block = f"{marker_open}\n{content}\n<!-- updated {stamp} -->\n{marker_close}"
        eol = "\r\n" if "\r\n" in text else "\n"
        block = block.replace("\n", eol)
        if exists:
            end += len(marker_close)
            old = text[start:end]
            if old == block:
                return unchanged, None
            new = text[:start] + block + text[end:]
            action, diff = "replaced", f"--- {old}\n+++ {block}"
        else:
            prefix = text.rstrip("\r\n") + 2 * eol if text else ""
            new = prefix + block + eol
            action, diff = "inserted", f"+++ {block}"
        return {"action": action, "diff": diff, "filepath": str(filepath)}, new

    original = _read(filepath)
    result, new = plan(original)
    if dry_run or new is None:
        return result

    # A newer writer may have won since the cheap check. Re-plan under a
    # nonblocking lease only for actual changes, never on the common path.
    from hook_runtime import lease_lock
    lease = filepath.with_name(f".{filepath.name}.token-optimizer.lease")
    with lease_lock(lease, acquire_timeout=0, reclaim_released=True) as acquired:
        if not acquired:
            raise BlockingIOError("instruction file busy")
        latest = _read(filepath)
        if latest != original:
            result, new = plan(latest)
        if new is not None:
            _write_atomic(filepath, new, latest)
        return result


def remove_managed_block(filepath, section, dry_run=False):
    """Remove a managed block from a file.

    Returns:
        dict with: action ("removed"|"not_found"), filepath
    """
    filepath = Path(filepath)
    original = _read(filepath)
    if original is None:
        return {"action": "not_found", "filepath": str(filepath)}

    marker_open = _MARKER_OPEN.format(section=section)
    marker_close = _MARKER_CLOSE.format(section=section)

    pattern = re.compile(
        r"(?:\r?\n)?" + re.escape(marker_open) + r".*?" + re.escape(marker_close) + r"(?:\r?\n)?",
        re.DOTALL,
    )
    match = pattern.search(original)
    if not match:
        return {"action": "not_found", "filepath": str(filepath)}

    new_content = original[:match.start()] + original[match.end():]
    # Clean up double blank lines left behind
    new_content = re.sub(r"\n{3,}", "\n\n", new_content)

    if dry_run:
        return {"action": "removed", "filepath": str(filepath)}

    _write_atomic(filepath, new_content, original)
    return {"action": "removed", "filepath": str(filepath)}


def check_staleness(filepath, section, max_age_hours=DEFAULT_MAX_AGE_HOURS):
    """Check if a managed block is stale (older than max_age_hours).

    Returns:
        dict with: stale (bool), age_hours (float|None), exists (bool)
    """
    filepath = Path(filepath)
    if not filepath.exists():
        return {"stale": False, "age_hours": None, "exists": False}

    content = filepath.read_text(encoding="utf-8")
    marker_open = _MARKER_OPEN.format(section=section)
    marker_close = _MARKER_CLOSE.format(section=section)

    pattern = re.compile(
        re.escape(marker_open) + r".*?" + re.escape(marker_close),
        re.DOTALL,
    )
    match = pattern.search(content)
    if not match:
        return {"stale": False, "age_hours": None, "exists": False}

    # Extract timestamp from block
    block_text = match.group(0)
    ts_match = _TIMESTAMP_PATTERN.search(block_text)
    if not ts_match:
        # No timestamp found, treat as stale
        return {"stale": True, "age_hours": None, "exists": True}

    try:
        block_time = datetime.fromisoformat(ts_match.group(1))
        age_hours = (datetime.now() - block_time).total_seconds() / 3600
        return {
            "stale": age_hours > max_age_hours,
            "age_hours": round(age_hours, 1),
            "exists": True,
        }
    except (ValueError, TypeError):
        return {"stale": True, "age_hours": None, "exists": True}
