"""Say repeated shell startup errors once per context, not on every Bash call.

A broken line in ``~/.bash_profile`` or ``~/.zshrc`` prints the same error at the top
of every command result, and each copy is then carried for the rest of the session.
The first copy reaches the model untouched. Later identical copies become one line
that still names the startup file and the failing lines, so nothing is hidden: the
model can always see that startup is broken, and where.

Only text the shell itself prints before the command runs is ever touched. The block
must sit at the very top, every line must be a startup-file diagnostic, and the file
must live in the home directory or /etc. Command output is never edited.

State machine, one JSON file per (session, agent) under ``shell-noise/``::

    UNSEEN --first copy delivered verbatim--> SEEN(digest)
    SEEN   --same block again-------------> SEEN   (block replaced by the short line)
    SEEN   --block text differs-----------> UNSEEN for the new text
    SEEN   --compaction or tool eviction--> UNSEEN for everything

Invariants
  * SEEN is recorded only after checking the delivered text still holds the block.
  * Anything unknown (no transcript, unreadable state, a gap too large to scan) is
    UNSEEN, so the failure direction is always "show the original".
  * Digests and a transcript offset are stored, never output text.
  * One atomic replace per write. Two parallel first copies are both shown; losing one
    of their writes costs one extra verbatim copy, never a hidden block. A write based
    on a pre-compaction read keeps its old offset, so the next read rescans and resets.

Kill switches: ``TOKEN_OPTIMIZER_SHELL_NOISE=0`` or ``TOKEN_OPTIMIZER_CARRY_SHRINK=0``.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile

FEATURE = "carry_shell_noise_shrink"
_OFF = ("0", "off", "false", "no")
_VERSION = 1
_MAX_BLOCK_CHARS = 1500      # stays inside the host's preview of an oversized result
_MAX_SEEN = 32
_MAX_SCAN = 32 * 1024 * 1024  # transcript growth we will scan for a compaction
_HOST_INLINE_CHARS = 30_000   # past this the host shows a preview: no saving to claim
_RESAVE = 262_144             # move the stored offset once this much was scanned

_RC = (r"(?:bashrc|bash_profile|bash_login|bash\.bashrc|profile|profile\.d/[\w.-]+|"
       r"zshrc|zshenv|zprofile|zlogin|zsh/z(?:shrc|shenv|profile|login))")
# bash:  /home/u/.bash_profile: line 50: /x/env: No such file or directory
_BASH = re.compile(r"(?P<file>/[^:\n]*/\.?" + _RC + r"): line (?P<line>\d+): \S.*\Z")
# zsh:   /home/u/.zshrc:source:12: no such file or directory: /x/env
_ZSH = re.compile(
    r"(?P<file>/[^:\n]*/\.?" + _RC + r"):(?:[\w.-]+:)?(?P<line>\d+): "
    r"(?:command not found|no such file or directory|permission denied|parse error|"
    r"bad option|no matches found|not an identifier|unmatched|can't|defining function)\b.*\Z")
# The command touches a startup file, or starts a shell that reads one: show everything.
_ABOUT_STARTUP = re.compile(
    r"(?:bash|zsh)(?:rc|env|_profile|_login)|zprofile|zlogin|\.profile|/profile\b|profile\.d|"
    r"\b(?:ba|z|da|k)?sh\s+(?:-\w+\s+)*(?:-\w*[lix]|--login)|\bexec\s+\S*sh\b|\bsu\b|\blogin\b")


class Tracked(dict):
    """A tool response that remembers what the hook delivered in its place."""

    delivered = None


def enabled():
    return not any(os.environ.get(name, "1").strip().lower() in _OFF for name in (
        "TOKEN_OPTIMIZER_SHELL_NOISE", "TOKEN_OPTIMIZER_CARRY_SHRINK"))


def _home():
    """The home folder as the shell writes it: C:\\Users\\u is /c/Users/u in Git Bash."""
    home = os.path.expanduser("~")
    drive = re.match(r"([A-Za-z]):[\\/]", home)
    if drive:
        home = "/%s/%s" % (drive.group(1).lower(), home[3:].replace("\\", "/"))
    return home.rstrip("/")


def split_block(stdout):
    """Return (startup error block, [(file, line)]) from the top of ``stdout``."""
    if not stdout or stdout[0] != "/":
        return "", []
    home, spots, end = _home(), [], 0
    while end < len(stdout) and end <= _MAX_BLOCK_CHARS:
        stop = stdout.find("\n", end)
        line = stdout[end:] if stop < 0 else stdout[end:stop]
        hit = _BASH.match(line) or _ZSH.match(line)
        if not hit:
            break
        folder = os.path.dirname(hit.group("file"))
        if not ((home and folder == home) or folder == "/etc" or folder.startswith("/etc/")):
            break
        spots.append((hit.group("file"), hit.group("line")))
        end = len(stdout) if stop < 0 else stop + 1
    if not spots or end > _MAX_BLOCK_CHARS:
        return "", []
    return stdout[:end], spots


def short_line(spots):
    """One line that still says which startup file fails, and where."""
    by_file = {}
    for name, line in spots:
        lines = by_file.setdefault(name, [])
        if line not in lines:
            lines.append(line)
    home = _home()
    parts = []
    for name, lines in by_file.items():
        if home and name.startswith(home + "/"):
            name = "~" + name[len(home):]
        parts.append("%s:%s" % (name, ",".join(lines)))
    return "[same shell startup errors: %s]" % " ".join(parts)


def _transcript(payload):
    """The transcript of the context this result enters, or "" when unknown."""
    path = str(payload.get("transcript_path") or "")
    agent = str(payload.get("agent_id") or "").strip()
    if path and agent:
        if not re.match(r"[\w-]+\Z", agent) or not path.endswith(".jsonl"):
            return ""
        path = os.path.join(path[:-6], "subagents", "agent-%s.jsonl" % agent)
    return path if path and os.path.isfile(path) else ""


def _state_path(store_id):
    root = os.environ.get("TOKEN_OPTIMIZER_SNAPSHOT_DIR", "").strip()
    if not root:
        from plugin_env import resolve_snapshot_dir
        root = str(resolve_snapshot_dir())
    name = hashlib.sha256(store_id.encode("utf-8", "replace")).hexdigest()[:32]
    return os.path.join(root, "shell-noise", name + ".json")


def _boundary_since(path, offset, size):
    """True when a compaction or tool eviction was logged after ``offset``."""
    from compact_markers import COMPACT_MARKERS, compact_boundary_id
    with open(path, "rb") as handle:
        handle.seek(offset)
        data = handle.read(size - offset)
    if not any(mark in data for mark in COMPACT_MARKERS):
        return False
    return any(compact_boundary_id(line) is not None for line in data.split(b"\n"))


def _load(store_id, transcript):
    """Digests known to be in context now, and whether the offset is worth saving."""
    size = os.path.getsize(transcript)
    start = _line_start(transcript, size)
    try:
        with open(_state_path(store_id), encoding="utf-8") as handle:
            state = json.load(handle)
        offset, seen = state["offset"], state["seen"]
        if (state["v"] != _VERSION or type(offset) is not int or not isinstance(seen, list)
                or state["transcript"] != _digest(transcript)
                or not 0 <= offset <= size or size - offset > _MAX_SCAN):
            return [], start, False
        if _boundary_since(transcript, offset, size):
            return [], start, False
        return [str(item) for item in seen], start, size - offset > _RESAVE
    except (OSError, ValueError, KeyError, TypeError):
        return [], start, False


def _line_start(path, size):
    """Offset of the last unfinished line, so a half-written row is read again."""
    back = min(size, 65_536)
    with open(path, "rb") as handle:
        handle.seek(size - back)
        cut = handle.read(back).rfind(b"\n")
    if cut < 0 and back < size:
        raise ValueError("unfinished row too long to place")
    return size - back + cut + 1


def _digest(text):
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:24]


def _save(store_id, transcript, offset, seen):
    path = _state_path(store_id)
    folder = os.path.dirname(path)
    os.makedirs(folder, mode=0o700, exist_ok=True)
    handle, temp = tempfile.mkstemp(prefix=".noise-", suffix=".tmp", dir=folder)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as out:
            json.dump({"v": _VERSION, "transcript": _digest(transcript), "offset": offset,
                       "seen": seen[-_MAX_SEEN:]}, out, separators=(",", ":"))
            out.flush()
            os.fsync(out.fileno())
        os.replace(temp, path)
    except BaseException:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise
    if os.name != "nt":
        folder_fd = os.open(folder, os.O_RDONLY)
        try:
            os.fsync(folder_fd)
        finally:
            os.close(folder_fd)


class Notice(object):
    """One Bash result that starts with shell startup errors."""

    def __init__(self, response, payload, store_id, block, spots, command):
        self.command, self.store_id, self.block = command, store_id, block
        self.transcript = _transcript(payload)
        self.original = self.stdout = response["stdout"]
        self.key, self.line = _digest(block), short_line(spots) + "\n"
        self.seen, self.offset, self.stale = _load(store_id, self.transcript)
        self.repeat = self.key in self.seen
        self.changed = self.repeat and len(self.line) < len(block)
        if self.changed:
            self.stdout = self.line + self.original[len(block):]
        self.response = Tracked(response, stdout=self.stdout)

    def finish(self, log_event, payload):
        """Log a cut and record what the model now holds, after the reply is written."""
        try:
            if self.changed and len(self.original) <= _HOST_INLINE_CHARS:
                tool_id = str(payload.get("tool_use_id") or "")
                log_event(self.command, self.block, self.line, feature=FEATURE,
                          idempotency_key="noise:%s:%s" % (self.store_id, tool_id)
                          if tool_id else None)
            if self.repeat:
                if self.stale:
                    _save(self.store_id, self.transcript, self.offset, self.seen)
                return
            shown = self.original if self.response.delivered is None else self.response.delivered
            if shown.startswith(self.block):
                _save(self.store_id, self.transcript, self.offset, self.seen + [self.key])
        except Exception:
            pass  # not recorded: the next copy is shown in full


def inspect(command, response, payload, store_id):
    """A Notice for a result that opens with startup errors, else None. Never raises."""
    try:
        if not isinstance(response, dict) or response.get("persistedOutputPath"):
            return None
        block, spots = split_block(response.get("stdout"))
        if not block or not store_id or not enabled() or _ABOUT_STARTUP.search(command):
            return None
        return Notice(response, payload, store_id, block, spots, command) if _transcript(
            payload) else None
    except Exception:
        return None


def shadow(command, response, payload, store_id):
    """Holdout control arm: change nothing, log what would have been cut."""
    notice = inspect(command, response, payload, store_id)
    if notice is None:
        return

    def log(command, original, compressed, feature, idempotency_key):
        from compression_log import log_compression_event
        from credential_patterns import redact_credentials
        log_compression_event(
            feature=feature, original_text=original, compressed_text=compressed,
            session_id=str(payload.get("session_id") or ""),
            command_pattern=redact_credentials(command)[:100], quality_preserved=True,
            verified=False, tier="opportunity", detail="holdout_control",
            idempotency_key=idempotency_key)
    notice.finish(log, payload)
