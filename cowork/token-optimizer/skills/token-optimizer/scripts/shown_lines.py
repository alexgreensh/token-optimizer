"""What the model was really shown, for the shrinkers that say "already shown".

A shrinker may only leave text out when the model still holds it. Three facts
decide that, and each one has to err towards showing the text again:

  - whether the host delivered a result whole or only a short stub of it;
  - whether the conversation was compacted since;
  - which file lines a printed range really is.

Pure stdlib, Python 3.9+, never raises.
"""
from __future__ import annotations

import hashlib
import os
import re
import stat
from pathlib import Path
from typing import Any, Optional

# New transcript bytes read per call. Past this the gap is not searched: what
# was shown before it is forgotten instead, which only costs a repeat.
MAX_SCAN_BYTES = 64 * 1024 * 1024

# Oldest read that a "still in context" note may point at.
MAX_REREAD_AGE_SECONDS = 3600

_MAX_CHECK_BYTES = 8 * 1024 * 1024
_MAX_SHELL_LINES = 12  # Shell startup errors printed above a result.

_SED_RANGE_RE = re.compile(r"^(\d+)(?:,(?:\d+|\$))?p$")
_FROM_LINE_RE = re.compile(r"^\+(\d+)$")
_HEAD_COUNT_RE = re.compile(r"^-(?:n|c)?-?\d+[kKmM]?$")


def shown_whole(text: str) -> bool:
    """True when the host puts ``text`` in the conversation without cutting it."""
    try:
        from bash_compress import _baseline_visible_chars
        return _baseline_visible_chars(len(text)) >= len(text)
    except Exception:
        return False


def context_transcript(payload: Any) -> str:
    """The file this call's result is written to. A subagent has its own."""
    if not isinstance(payload, dict):
        return ""
    path = str(payload.get("transcript_path") or "")
    agent = str(payload.get("agent_id") or "").strip()
    if path and agent and not Path(path).name.startswith("agent-"):
        name = agent if agent.startswith("agent-") else "agent-" + agent
        if Path(name).name != name:
            return ""
        path = str(Path(path).with_suffix("") / "subagents" / (name + ".jsonl"))
    return path


def compaction_epoch(transcript_path: Any, prev_state: dict[str, Any]) -> str:
    """Signature that changes whenever earlier output may have left the context.

    An unchanged transcript costs one stat(). Growth is read in full from the
    end of the last complete line. A gap too large to read, a shorter file or
    another transcript for the same store changes the signature too. Returns
    ``""`` when there is no transcript.
    """
    if not transcript_path or not isinstance(transcript_path, str):
        return ""
    try:
        path = Path(transcript_path)
        if path.is_symlink() or not path.is_file():
            return ""
        st = path.stat()
        p_hash = hashlib.sha256(str(path).encode("utf-8", errors="replace")).hexdigest()[:16]
        prev = prev_state.get("epoch_meta")
        prev = prev if isinstance(prev, dict) and isinstance(prev.get("epoch"), str) else {}
        same_file = prev.get("path_hash") == p_hash
        if same_file and prev.get("size") == st.st_size and prev.get("mtime_ns") == st.st_mtime_ns:
            return prev["epoch"]

        count = int(prev.get("compact_count", 0) or 0)
        # "scanned" is missing in an index written before it existed. That one
        # may have skipped bytes, so its past is as unknown as another file's.
        scanned = prev.get("scanned")
        if not prev:
            # Nothing on record yet: there is nothing to forget, only a start.
            scanned = st.st_size
        elif (not same_file or not isinstance(scanned, int) or scanned > st.st_size
              or st.st_size - scanned > MAX_SCAN_BYTES):
            count += 1
            scanned = st.st_size
        else:
            found, scanned = _boundaries(path, scanned, st.st_size)
            count += found
        epoch = "c%d" % count
        prev_state["epoch_meta"] = {
            "path_hash": p_hash, "size": st.st_size, "mtime_ns": st.st_mtime_ns,
            "scanned": scanned, "compact_count": count, "epoch": epoch,
        }
        return epoch
    except Exception:
        return ""


def _boundaries(path: Path, start: int, end: int) -> tuple[int, int]:
    """(compactions in ``start``..``end``, offset after the last complete line).

    A row still being written is looked at now and again once it is complete,
    so it can be counted twice but never missed.
    """
    from compact_markers import compact_boundary_id
    found = 0
    offset = start
    with path.open("rb") as stream:
        stream.seek(start)
        while offset < end:
            line = stream.readline(end - offset)
            if not line:
                break
            if ((b"compact" in line or b"context_management" in line)
                    and compact_boundary_id(line, "off%d" % offset) is not None):
                found += 1
            if not line.endswith(b"\n"):
                break
            offset += len(line)
    return found, offset


def numbers_lines(stages: list[list[str]]) -> bool:
    """True when the command itself prints a line number before every line.

    Without that, a leading number is data: two rows that differ only there
    are different rows.
    """
    for argv in stages:
        cmd = argv[0].rsplit("/", 1)[-1].lower() if argv else ""
        if cmd in ("nl", "bat"):
            return True
        if cmd == "cat" and any(a in ("--number", "--number-nonblank")
                                or re.match(r"^-[A-Za-z]*[nb]", a) for a in argv[1:]):
            return True
    return False


def _file_lines(path: str) -> list[str]:
    """The file's lines now, or [] when it is not a plain file of moderate size."""
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    try:
        with os.fdopen(os.open(path, flags), "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_CHECK_BYTES:
                return []
            return stream.read(_MAX_CHECK_BYTES).decode("utf-8", "replace").splitlines()
    except OSError:
        return []


def file_line_of_output(stages: list[list[str]], text: str, path: str) -> Optional[int]:
    """File line number that the first line of ``text`` stands for, or None.

    The shell may print its own lines above or below the command's output, so the
    range the command asked for is compared with the file before it is claimed.
    """
    first = first_line_number(stages, text)
    lines = text.splitlines()
    if first is None or not lines:
        return None
    have = _file_lines(path)
    for above in range(min(_MAX_SHELL_LINES, len(lines))):
        for below in range(min(3, len(lines) - above)):
            body = lines[above:len(lines) - below]
            if have[first - 1:first - 1 + len(body)] == body:
                return first - above
    return None


def first_line_number(stages: list[list[str]], text: str) -> Optional[int]:
    """File line number the command starts at, or None when it is not certain.

    ``stages`` is a pipeline that reads one file through line filters. Only
    forms that print one unbroken range are understood.
    """
    # Characters that Python counts as line ends and the shell tools do not.
    if len(text.splitlines()) != text.count("\n") + (not text.endswith("\n")):
        return None
    first = 1
    for index, argv in enumerate(stages):
        cmd = argv[0].rsplit("/", 1)[-1].lower()
        args = argv[1:]
        if index == 0:
            args = args[:-1]  # The file. Flags after it are not understood below.
        if cmd == "cat" and not args:
            continue
        if cmd == "head" and (not args or (len(args) == 1 and _HEAD_COUNT_RE.match(args[0]))
                              or (len(args) == 2 and args[0] in ("-n", "-c"))):
            continue
        if cmd in ("sed", "gsed") and len(args) == 2 and args[0] == "-n":
            match = _SED_RANGE_RE.match(args[1])
        elif cmd == "tail" and len(args) == 2 and args[0] == "-n":
            match = _FROM_LINE_RE.match(args[1])
        elif cmd == "tail" and len(args) == 1:
            match = _FROM_LINE_RE.match(args[0][2:] if args[0].startswith("-n") else args[0])
        else:
            match = None
        if match is None:
            return None
        first += max(1, int(match.group(1))) - 1
    return first


def read_still_in_context(
    entry: dict[str, Any] | None,
    st: os.stat_result,
    *,
    tool_use_id: str,
    now: float,
    expected_content_hash: str = "",
) -> bool:
    """Strict proof that ``entry`` represents a verified full, unchanged,
    un-edited read that is still in context."""
    if not entry or not isinstance(entry, dict):
        return False
    # Require a verified delivery with a matching content hash (never metadata-only).
    if not expected_content_hash or not isinstance(expected_content_hash, str):
        return False
    entry_hash = entry.get("content_hash")
    if not isinstance(entry_hash, str) or not entry_hash or entry_hash != expected_content_hash:
        return False
    # Unconfirmed pending reads, legacy pre-confirmation rows, and active
    # recovery/delta substitutions do not prove full delivery.
    if entry.get("pending_read") or entry.get("recovery") or entry.get("delta_debit_tokens"):
        return False
    # Exact file identity check (mtime_ns + size_bytes).
    if int(entry.get("mtime_ns", 0) or 0) != st.st_mtime_ns:
        return False
    if int(entry.get("size_bytes", 0) or 0) != st.st_size:
        return False
    # Duplicate hook fire for the same tool_use_id is NOT a second read.
    if not str(tool_use_id or "").strip() or entry.get("last_tool_use_id") == tool_use_id:
        return False
    # Must have a recorded full-file read `[0, 0]`. An Edit/Write clears
    # `ranges_seen` to `[]`, and a ranged Read records `[offset, limit]`.
    ranges_seen = entry.get("ranges_seen") or []
    has_full_read = any(
        isinstance(r, (list, tuple)) and len(r) == 2 and r[0] == 0 and r[1] == 0
        for r in ranges_seen
    )
    if not has_full_read:
        return False
    # If the prior Read was replaced by a skeleton/structure map rather than
    # showing the full file, do not claim the full file is in context.
    if entry.get("last_replacement_type"):
        return False
    # Recency check: only reference a read within the last hour.
    last_access = float(entry.get("last_access") or 0.0)
    if last_access <= 0 or (now - last_access) < 0 or (now - last_access) > MAX_REREAD_AGE_SECONDS:
        return False
    return True
