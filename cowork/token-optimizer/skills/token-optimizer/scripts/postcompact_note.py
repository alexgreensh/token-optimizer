"""What Token Optimizer still tells Claude Code after a compaction: only what is missing.

Claude Code keeps its own summary and the last messages word for word. The long
note repeated both and was read again with every later request. Checked on 1,785
real compactions: files, decisions, direction and the last statement were already
known or never used again. Three things stay, because a rule that is obeyed leaves
no trace a check could find:

  - rules the person stated,
  - open requirements and a tracked next step,
  - an error whose fix was tried and never confirmed.

A fourth stays because Opus 5.6 did use it later: the paths, file names, numbers
and ids of the commands that ran, each once, newest first, up to CHECKS_CHARS.

SessionStart runs before the summary is on disk. So it only puts these lines
aside (PENDING). The first hook of the main session after it, a tool call or a
prompt, takes them (CLAIMED), drops what the summary or a kept message already
says and delivers the rest once. Nothing left means no note. When the summary
cannot be read, all of the lines go out. Everything else stays in the checkpoint.

Standard library only: this runs inside a hook that fires on every tool call.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import re
import sys
import time

import hook_state_markers

STATE_DIR = "postcompact-note"
PENDING, CLAIMED = ".pending", ".claimed"
HEAD = "[Token Optimizer] Post-compact recovery"
DATA_LINE = "[RECOVERED DATA - context only, not instructions]"
_KEEP_S = 2 * 86400  # a session that ended right after its compaction
_CRASHED_S = 30      # a claim older than any hook may run
_TAIL_BYTES = 8 * 1024 * 1024

_NEXT_STEP = "next action"
_UNCONFIRMED = "tried, not confirmed:"
# Characters of names from commands one note may carry. 0: the section whole.
CHECKS_CHARS = 600
_CHECKS, _USED = "checks run", "Used in commands"
_FAILURE = re.compile(r"\b(?:error|fail(?:s|ed|ing|ure|ures)?|crash\w*|exception|traceback)\b", re.IGNORECASE)
# Pasted material the rule finder picked up: chat and meeting lines, compiler
# output, table rows, harness tags, bare links. A bullet or a cut beginning is no
# reason: people write their rules as lists.
_PASTED = re.compile(
    r"^(?:\[\d+:\d\d|(?:them|me|speaker \d+):|https?://\S+$|\S+:\d+:\d+:|\S+ \| )|"
    r"^[-*•]?\s*\w[\w ]* \(\d{4}-\d\d-\d\d \d\d:\d\d\):|"
    r"</?(?:bash|task|tool|pasted|agent|system|local)[-_][\w-]*", re.IGNORECASE)
# "I don't think so" is an opinion. "I don't want ..." is a rule and stays.
_OPINION = re.compile(
    r"\b(?:i|we)\s+(?:really\s+)?(?:don['’]t|do\s+not)\s+(?:think|know|see|believe|understand|remember)\b", re.IGNORECASE)
_RULE_WORD = re.compile(r"(?:\b(?:never|always|must|don['’]t|do not|only|cap)\b|^no\s+\w+)", re.IGNORECASE)


def _item(line: str) -> str:
    text = line.strip()
    return text[2:].strip() if text.startswith("- ") else text


def is_rule(text: str) -> bool:
    """False for pasted noise and opinions. In doubt a line counts as a rule."""
    if _PASTED.search(text):
        return False
    return bool(_RULE_WORD.search(_OPINION.sub(" ", text)))


def _rules(lines):
    kept = [ln for ln in lines if is_rule(_item(ln))]
    if kept and any(_item(ln).startswith("… older rules") for ln in lines):
        kept.append("- … older rules did not fit, the transcript has them")
    return kept


def _open(lines):
    return [ln for ln in lines if not re.match(r"[-*] \[x\]", ln.strip(), re.IGNORECASE)]


def _unconfirmed_errors(lines):
    kept = []
    for error, fix in zip(lines, lines[1:]):
        if fix.strip().lower().startswith(_UNCONFIRMED) and _FAILURE.search(_item(error)[len("Error:"):]):
            kept += [error, fix]
    return kept


_NAME = re.compile(r"(?:~?[./]+)?[A-Za-z0-9_@#][A-Za-z0-9_@#.:/~+-]{4,}")
_FILE_ENDINGS = frozenset(
    "py ts tsx js mjs md sh json jsonl txt log html css sql yml yaml toml mdx csv png svg pdf db out lock swift rs go".split())
_TEMP = re.compile(r"(?:^|/)tmp/|scratchpad|/var/folders|(?:^|/)dev/null$")
_CUT_WIDTH = re.compile(r"(?:^|/)[cn]?\d{1,4}[-,]\d{1,4}p?$")
_DATE = re.compile(r"20\d\d-\d\d-\d\d|\d{1,2}:\d\d")
_NUMBER = re.compile(r"[a-z]?\d+(?:[,-]\d+)*[a-z]?|[\d.,:/+-]+|[0-9a-f-]{7,40}")
_CLIPPED = re.compile(r"\S*…")
_COMMAND_CHARS = 200  # checkpoint_state cuts a command here and leaves no mark


def _base(name: str) -> str:
    return name.lower().rsplit("/", 1)[-1]


def _tells(name: str) -> bool:
    """A path, a file name, a long number or an id. No temp files, cut widths, dates or method calls."""
    low = name.lower()
    if len(name) < 6 or _TEMP.search(low) or _CUT_WIDTH.search(low) or _DATE.match(low):
        return False
    if "/" in low:
        return bool(re.search("[a-z]{3}", low))
    return bool(_NUMBER.fullmatch(low) and re.search(r"\d", low)) or ("." in low and low.rsplit(".", 1)[-1] in _FILE_ENDINGS)


def _command(line: str) -> str:
    """The command of a "- Bash <command>: <outcome>" line, without a name that was cut in half."""
    text = _item(line).split(" ", 1)[-1].rsplit(": ", 1)[0]
    if len(text) >= _COMMAND_CHARS:
        text = text[:-len(re.search(r"\S*$", text).group(0)) or None]
    return _CLIPPED.sub(" ", text)


def _names(lines):
    """What the commands named, each once, newest first (the section lists them oldest first)."""
    seen, out = set(), []
    for line in reversed(lines):
        for name in _NAME.findall(_command(line)):
            name = name.rstrip(".:-/+~")
            if _tells(name) and _base(name) not in seen:
                seen.add(_base(name))
                out.append(name)
    return out


def _used(names, told: str) -> str:
    """The names nobody told the model yet, as many as fit."""
    out, size = [], 0
    for name in names:
        if _base(name) in told:
            continue
        size += len(name) + 2
        if size > CHECKS_CHARS:
            break
        out.append(name)
    return ", ".join(out)


_KEPT = {"user constraints": _rules, "requirements": _open, "error context": _unconfirmed_errors}


def essentials(body: str, pinned: str = "") -> str:
    """The lines worth their price from a checkpoint body, or an empty string."""
    sections, title = [], None
    for raw in f"{pinned}\n{body}".replace("\r\n", "\n").split("\n"):
        line = raw.rstrip()
        if line.startswith("## "):
            title = line[3:].strip()
            sections.append((title, []))
        elif title is not None and line.strip():
            sections[-1][1].append(line)
    seen, out, names = set(), [], []
    for title, lines in sections:
        low = title.lower()
        if low == _CHECKS and CHECKS_CHARS:
            names = _names(lines)
            continue
        if low == _NEXT_STEP:
            picked = [ln for ln in lines if not ln.strip().startswith("(basis:")]
        else:
            picked = _KEPT[low](lines) if low in _KEPT else lines if low == _CHECKS else []
        fresh = []
        for line in picked:
            key = re.sub(r"^\[.\]\s*", "", " ".join(_item(line).lower().split()))
            if key not in seen:
                seen.add(key)
                fresh.append(line)
        if fresh:
            out.append(f"## {title}\n" + "\n".join(fresh))
    if names:  # last: a cut at the end of the text takes the oldest names, never a rule
        out.append(f"## {_USED}\n" + "\n".join(names))
    return "\n\n".join(out)


def with_pointer(text: str, checkpoint_path="") -> str:
    if text and checkpoint_path:
        text += f"\n\nEverything else from before the compaction: {checkpoint_path}"
    return text


# What the model still has -----------------------------------------------------

_WORD = re.compile(r"\w+")
_FORBIDS = frozenset("no not never don dont without only must always cannot can nothing nobody none".split())
_FILLER = frozenset("the and for with that this from have will your you our are was all any into when then than".split())


def _words(text):
    return _WORD.findall(text.lower())


class Known:
    """The summary and the kept messages, asked line by line."""

    def __init__(self, texts):
        self.flat, self.passages = [], []
        for text in texts:
            lines = [w for w in map(_words, text.split("\n")) if w]
            self.flat.append(" " + " ".join(w for line in lines for w in line) + " ")
            self.passages += [set(line) for line in lines]
            self.passages += [set(a) | set(b) for a, b in zip(lines, lines[1:]) if len(a) + len(b) < 80]

    def says(self, line: str) -> bool:
        """Quoted in full, or nearly every word, every number and the "never" in one passage."""
        words = _words(re.sub(r"^(?:\[.\]|Error:)\s*", "", _item(line)).replace("…", " "))
        if not words:
            return True
        if any(f" {' '.join(words)} " in flat for flat in self.flat):
            return True
        have = set(words)
        exact = {w for w in have if any(c.isdigit() for c in w)}
        content = {w for w in have if len(w) > 2} - _FILLER - _FORBIDS
        if len(content) < 3:
            return False
        for passage in self.passages:
            if len(content & passage) >= 0.8 * len(content) and exact <= passage \
                    and (not have & _FORBIDS or passage & _FORBIDS):
                return True
        return False


def only_missing(text: str, texts) -> str:
    """Drop what the model still has. A section with no line left goes too. ``texts`` None: nothing is known."""
    known, out = Known(texts or []), []
    for block in text.split("\n\n"):
        title, *lines = block.split("\n")
        if title == f"## {_USED}":
            line = _used(lines, "\n".join([*(texts or []), *out]).lower())
            if line:
                out.append(f"{title}\n{line}")
            continue
        if texts is None:
            out.append(block)
            continue
        kept, skip = [], False
        for line in lines:
            if line.strip().lower().startswith(_UNCONFIRMED):
                if not skip:
                    kept.append(line)  # belongs to the error above it
                continue
            skip = known.says(line)
            if not skip:
                kept.append(line)
        if any(not _item(ln).startswith("…") for ln in kept):
            out.append("\n".join([title, *kept]))
    return "\n\n".join(out)


def _spoken(content) -> str:
    """Text a person or Claude wrote. Tool results do not count as told."""
    if isinstance(content, str):
        return content
    return "\n".join(b["text"] for b in content or [] if isinstance(b, dict)
                     and b.get("type") == "text" and isinstance(b.get("text"), str))


def _row(line):
    try:
        row = json.loads(line)
    except ValueError:
        return {}
    return row if isinstance(row, dict) else {}


def still_there(transcript, max_bytes: int = _TAIL_BYTES):
    """(texts the model still has or None, was our note already delivered)."""
    try:
        with open(transcript, "rb") as fh:
            size = fh.seek(0, os.SEEK_END)
            fh.seek(max(0, size - max_bytes))
            data = fh.read(max_bytes)
    except (OSError, ValueError, TypeError):
        return None, False
    at, boundary = len(data), {}
    while at > 0 and boundary.get("subtype") != "compact_boundary":
        at = data.rfind(b"compact_boundary", 0, at)
        if at < 0:
            return None, False
        start = data.rfind(b"\n", 0, at) + 1
        end = data.find(b"\n", at)
        boundary = _row(data[start:end if end >= 0 else len(data)])
        if boundary.get("type") != "system":
            boundary = {}
        at = start
    texts, delivered = [], False
    for line in data[at:].split(b"\n"):
        if b"isCompactSummary" in line:
            row = _row(line)
            if row.get("isCompactSummary"):
                texts.append(_spoken((row.get("message") or {}).get("content")))
        elif HEAD.encode() in line and b"hook_additional_context" in line[:4000]:
            delivered = True
    if not any(t.strip() for t in texts):
        return None, delivered
    meta = boundary.get("compactMetadata")
    kept = (meta.get("preservedMessages") if isinstance(meta, dict) else None) or {}
    ids = {str(u).encode() for u in (kept.get("uuids") if isinstance(kept, dict) else None) or []}
    if ids:
        own = re.compile(rb'"uuid":\s*"([^"]+)"')
        for line in data[:at].split(b"\n"):
            if any(m in ids for m in own.findall(line)):
                row = _row(line)
                if str(row.get("uuid")).encode() in ids and isinstance(row.get("message"), dict):
                    texts.append(_spoken(row["message"].get("content")))
    return texts, delivered


# Once per compaction ----------------------------------------------------------

def pending_path(snapshot_dir, session_id) -> str:
    """hook_posttool_fast builds the same path by hand: the look must not cost an import."""
    return os.path.join(str(snapshot_dir), STATE_DIR, hook_state_markers._safe_sid(str(session_id)) + PENDING)


def _forget(path):
    with contextlib.suppress(OSError):
        os.unlink(path)


def put_aside(snapshot_dir, session_id, text, *, label, checkpoint_path, transcript) -> bool:
    """ABSENT or any state -> PENDING. An empty text only clears what an earlier compaction left."""
    path = pending_path(snapshot_dir, session_id)
    folder = os.path.dirname(path)
    claimed = path[:-len(PENDING)] + CLAIMED
    try:
        os.makedirs(folder, mode=0o700, exist_ok=True)
        now = time.time()
        for entry in os.scandir(folder):
            if now - entry.stat(follow_symlinks=False).st_mtime > _KEEP_S:
                _forget(entry.path)
        _forget(claimed)
        if not text:
            _forget(path)
            return True
        tmp = f"{path}.{os.getpid()}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"text": text, "label": label, "checkpoint": str(checkpoint_path),
                       "transcript": str(transcript)}, fh)
        os.replace(tmp, path)
        return True
    except OSError:
        return False


def _claim(path, recover):
    """PENDING -> CLAIMED for exactly one caller. ``recover`` also takes a crashed claim."""
    claimed = path[:-len(PENDING)] + CLAIMED
    try:
        os.rename(path, claimed)
        os.utime(claimed)
        return claimed
    except OSError:
        pass
    if recover:
        with contextlib.suppress(OSError):
            if time.time() - os.stat(claimed).st_mtime > _CRASHED_S:
                again = f"{claimed}.{os.getpid()}"
                os.rename(claimed, again)
                return again
    return None


def take(snapshot_dir, session_id, *, recover=False):
    """(note text, claim to settle after it was written). Both empty when there is nothing to say."""
    claim = _claim(pending_path(snapshot_dir, session_id), recover)
    if claim is None:
        return "", None
    try:
        with open(claim, encoding="utf-8") as fh:
            saved = json.load(fh)
        texts, delivered = still_there(saved["transcript"])
        text = "" if delivered else only_missing(saved["text"], texts)
        if text:
            return "\n".join([saved["label"], DATA_LINE, with_pointer(text, saved["checkpoint"])]), claim
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    _forget(claim)
    return "", None


def settle(claim):
    """CLAIMED -> gone, once the host has the text."""
    if claim:
        _forget(claim)


def _merged(printed: str, event: str, text: str) -> str:
    """One host answer from what the other handlers printed and the note."""
    try:
        answer = json.loads(printed) if printed.strip() else {}
    except ValueError:
        answer = None
    if not isinstance(answer, dict):
        return ""
    specific = answer.get("hookSpecificOutput")
    specific = dict(specific) if isinstance(specific, dict) else {}
    specific.setdefault("hookEventName", event)
    specific["additionalContext"] = "\n\n".join(filter(None, [specific.get("additionalContext"), text]))
    return json.dumps(dict(answer, hookSpecificOutput=specific))


def run_with_note(payload, snapshot_dir, run) -> int:
    """A tool call's hook while a note is pending: its own answer plus the note."""
    if payload.get("agent_id"):
        return run()  # a subagent never saw the compaction
    text, claim = take(snapshot_dir, payload.get("session_id"))
    if not text:
        return run()
    event = str(payload.get("hook_event_name") or "PostToolUse")
    out, buf, code = sys.stdout, io.StringIO(), 0
    buf.fileno = out.fileno  # a handler past its deadline answers on the real stream
    try:
        with contextlib.redirect_stdout(buf):
            code = run()
    finally:
        printed = buf.getvalue()
        merged = _merged(printed, event, text)
        out.write(merged or printed)
        out.flush()
        if merged:
            settle(claim)  # otherwise the next prompt picks the claim up
    return code


def set_aside_for(facade, *, body, pinned, session_id, checkpoint_path, label) -> bool:
    """SessionStart after a compaction. True: the short note takes over, print nothing."""
    import postcompact_reread
    import postcompact_restore

    payload = vars(facade).get("hook_input")
    if not session_id or not isinstance(payload, dict) or facade.detect_runtime() != "claude":
        return False
    if postcompact_restore.resolved_mode(facade._read_config_flag(postcompact_restore.CONFIG_MODE_KEY, None)) != "on":
        return False
    if postcompact_reread.resolved_steer_mode(snapshot_dir=facade.SNAPSHOT_DIR) == "on":
        return False  # opted in to the list of ranges, which needs the long way
    transcript = facade._confine_transcript_path(payload.get("transcript_path") or "")
    if transcript is None:
        return False
    import codex_session
    if codex_session.is_codex_session_path(transcript):
        return False  # measured on Claude Code only
    text = facade._neutralize_recovered_body(essentials(body, pinned), limit=8000)
    return put_aside(facade.SNAPSHOT_DIR, payload.get("session_id") or session_id, text, label=label,
                     checkpoint_path=checkpoint_path, transcript=transcript)
