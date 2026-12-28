"""What the model really holds of a file, and what a Read could really bring in."""
from __future__ import annotations

import hashlib
import json
import os
import re

# The host cuts one Read at 25,000 tokens. Past 256 KB it may refuse it with a
# one-line error, so nothing above that size counts as avoided.
HOST_READ_BYTES = 256 * 1024
HOST_READ_TOKENS = 25_000
_WINDOWS = (1 << 20, 4 << 20, 32 << 20)
_ROW_ID = re.compile(rb'"uuid":\s*"([^"]{1,64})"')
_USER_ROW = re.compile(rb'"type":\s*"user"')


def avoidable_tokens(size_bytes, tokens):
    """The most a full Read of this file could have added to the context."""
    return 0 if size_bytes > HOST_READ_BYTES else min(int(tokens), HOST_READ_TOKENS)


def avoidable_file_tokens(path):
    from token_estimate import estimate_file_tokens
    try:
        size = os.stat(path).st_size
        return avoidable_tokens(size, estimate_file_tokens(path, size_bytes=size)) if size <= HOST_READ_BYTES else 0
    except OSError:
        return 0


def once(kind, session_id, path):
    """A receipt that lets one file earn one credit per session."""
    return kind + ":" + hashlib.sha256(f"{session_id}\0{path}".encode("utf-8", "replace")).hexdigest()


def rewound(transcript_path, tool_use_id):
    """True when /rewind dropped the turn that holds this call's result.

    The transcript only grows, so the dropped rows stay in the file. A prompt
    typed after a rewind hangs off a row older than the result; in a straight
    conversation every later prompt hangs off the result or something after it.
    """
    if not transcript_path or not tool_use_id:
        return False
    wanted = re.compile(rb'"tool_use_id":\s*' + re.escape(json.dumps(str(tool_use_id)).encode()))
    try:
        with open(transcript_path, "rb") as source:
            size = source.seek(0, 2)
            for window in _WINDOWS:
                source.seek(max(0, size - window))
                data = source.read(window)
                found = wanted.search(data)
                if found or window >= size:
                    break
    except OSError:
        return False
    if not found:
        return size > _WINDOWS[-1]  # Too far back to prove it is still held.
    tail = data[data.rfind(b"\n", 0, found.start()) + 1:]
    held = None
    for line in tail.split(b"\n"):
        if not _USER_ROW.search(line) or b'"tool_result"' in line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict) or row.get("type") != "user" or any(
                row.get(flag) for flag in ("isSidechain", "isMeta", "isCompactSummary")):
            continue
        parent = row.get("parentUuid")
        if parent:
            held = held if held is not None else set(_ROW_ID.findall(tail))
            if str(parent).encode() not in held:
                return True
    return False


def _apply(text, old, new, replace_all):
    if not old:
        return {new}
    if old not in text:
        return set()
    count = -1 if replace_all else 1
    results = {text.replace(old, new, count)}
    if not new and not old.endswith("\n"):
        results.add(text.replace(old + "\n", new, count))  # The host drops the emptied line too.
    return results


def edit_explains(payload, before, after):
    """True when the model's own edit accounts for every byte that changed.

    A formatter can run between the edit and this hook. The model never saw
    that change, so the file on disk is then no baseline for a later diff.
    """
    args = payload.get("tool_input") or {}
    tool = payload.get("tool_name")
    if not isinstance(args, dict) or not isinstance(before, str):
        return False
    before, after = before.replace("\r\n", "\n"), after.replace("\r\n", "\n")
    if tool == "Write":
        return isinstance(args.get("content"), str) and args["content"].replace("\r\n", "\n") == after
    edits = args.get("edits") if tool == "MultiEdit" else [args]
    if tool not in ("Edit", "MultiEdit") or not isinstance(edits, list) or not edits:
        return False
    texts = {before}
    for edit in edits:
        old, new = (edit.get("old_string"), edit.get("new_string")) if isinstance(edit, dict) else (None, None)
        if not isinstance(old, str) or not isinstance(new, str):
            return False
        old, new = old.replace("\r\n", "\n"), new.replace("\r\n", "\n")
        texts = {result for text in texts for result in _apply(text, old, new, edit.get("replace_all"))}
        if len(texts) > 8:
            return False
    return after in texts
