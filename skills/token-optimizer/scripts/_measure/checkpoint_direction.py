"""Bounded recovery of recent user direction and checkpoint constraints."""
import json
import re
from pathlib import Path

WINDOW_BYTES = 8 * 1024 * 1024
BLOCK_BYTES = 64 * 1024
_QUESTION = re.compile(r"\?|TODO|FIXME|HACK|XXX", re.IGNORECASE)
_RULE = re.compile(r"(?:\b(?:never|always|must|don['’]t|do not|only|cap)\b|^no\s+(?!no\b)\w+)", re.I)
_PING = re.compile(r"^(?:ok(?:ay)?|yes|yep|no|nope|thanks|thank you|continue|proceed|go on|remove|status(?:\s+(?:plz|please))?|/\S+)[.!?\s]*$", re.I)


MAX_RULES = 16
_RULE_CHARS = 2400  # the restore prints about 4,000 characters in all
_NEWEST_CHARS, _OLDER_CHARS = 1500, 400


def _excerpt(text, limit):
    """Keep both ends of a long message: the last sentence is often the ask."""
    if len(text) <= limit:
        return text
    tail = limit // 3
    return text[:limit - tail].rstrip() + ' … [cut] … ' + text[-tail:].lstrip()


def _rules_full(rules):
    return len(rules) >= MAX_RULES or (
        len(rules) >= 8 and sum(len(r['text']) for r in rules) >= _RULE_CHARS)


def has_question(text):
    """Use native substring search for ASCII. Preserve Unicode case matching."""
    if not text.isascii():
        return bool(_QUESTION.search(text))
    upper = text.upper()
    return "?" in text or "TODO" in upper or "FIXME" in upper or "HACK" in upper or "XXX" in upper


def _reverse_lines(path, rollout_limit=None):
    """Yield complete JSONL records from the last bounded window, newest first."""
    with open(path, 'rb') as stream:
        end = stream.seek(0, 2)
        if rollout_limit is not None and not WINDOW_BYTES < end <= rollout_limit:
            return  # let the normal streaming or indexed rollout reader handle it
        floor = max(0, end - WINDOW_BYTES)
        pending = b''
        while end > floor:
            start = max(floor, end - BLOCK_BYTES)
            stream.seek(start)
            data = stream.read(end - start) + pending
            pieces = data.split(b'\n')
            pending = pieces[0]
            for line in reversed(pieces[1:]):
                if line:
                    yield line
            end = start
        if floor == 0 and pending:
            yield pending


def merge_constraints(recent, cached):
    """Preserve older cached rules, with recent duplicates taking priority."""
    result = []
    seen = set()
    for item in reversed(list(cached or []) + list(recent or [])):
        if not isinstance(item, dict) or not isinstance(item.get('text'), str):
            continue
        key = ' '.join(item['text'].lower().split())
        if key and key not in seen:
            if _rules_full(result):
                break
            seen.add(key)
            result.append(item)
    return list(reversed(result))


def rules_left_out(recent, cached, kept):
    """True when an older rule did not fit, so the restore can say so."""
    def keys(items):
        return {' '.join(i['text'].lower().split()) for i in items or []
                if isinstance(i, dict) and isinstance(i.get('text'), str) and i['text'].strip()}
    return bool((keys(recent) | keys(cached)) - keys(kept))


def merge_rules(task, cached):
    """Carry the last save's rules into ``task`` and note when some did not fit."""
    recent, older = task.get('user_constraints'), cached.get('user_constraints')
    kept = task['user_constraints'] = merge_constraints(recent, older)
    task['user_constraints_left_out'] = bool(
        task.get('user_constraints_left_out') or cached.get('user_constraints_left_out')
        or rules_left_out(recent, older, kept))


def rollout_tail(path, count, max_line, max_size, fallback):
    """Read a bounded suffix when it contains enough valid Codex records.

    Preserve the indexed reader above max_size and the full reader for sparse
    or malformed tails. The first line after a seek may be a partial record.
    """
    from collections import deque
    # The reverse reader discards the first (possibly partial) line, so
    # every retained record, including its newline, fits within the window.
    if count and WINDOW_BYTES <= max_line:
        rows = deque(maxlen=count)
        try:
            for line in _reverse_lines(path, max_size):
                try:
                    record = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if isinstance(record, dict):
                    rows.appendleft(record)
                    if len(rows) == count:
                        return rows
        except OSError:
            pass
    return deque(fallback(path), maxlen=count)


def reuse_redaction(redact):
    """Remember one bounded input for the lifetime of this extraction only."""
    from functools import lru_cache

    cached = lru_cache(maxsize=1)(redact)

    def apply(text):
        if isinstance(text, str) and len(text) <= BLOCK_BYTES:
            return cached(text)
        return redact(text)

    return apply


def scan(path, user_text, redact, checkpoint_state, max_line):
    """Return (older rules left out, recent direction, rules)."""
    recent, constraints, seen, left_out = [], [], set(), False
    previous = previous_line = None
    try:
        for line in _reverse_lines(path):
            # Once direction is full, an identical record cannot contribute
            # a new constraint. Keep looking for earlier distinct sources.
            if len(recent) == 3 and line == previous_line:
                continue
            if len(line) > max_line or b'"user"' not in line:
                continue
            try:
                record = json.loads(line)
            except (ValueError, UnicodeDecodeError):
                continue
            if not isinstance(record, dict) or record.get('type') != 'user' or record.get('isSidechain'):
                continue
            raw = user_text(record)
            if not raw.strip():
                continue
            text = redact(raw).strip()
            previous_line = line if len(line) <= BLOCK_BYTES else None
            ident = record.get('uuid')
            if len(recent) < 3 and not _PING.fullmatch(text) and len(text.split(None, 1)) >= 2:
                recent.append({'text': _excerpt(text, _OLDER_CHARS if recent else _NEWEST_CHARS), 'source': {'kind': 'user_message', 'id': ident}})
            # Newest first. Identical text can only repeat already-seen rules.
            # Keep every direction and its source above, even on a repeat.
            if len(recent) == 3 and left_out:
                break
            if text == previous or left_out:
                continue
            previous = text
            for sentence in reversed(checkpoint_state._sentences(text)):
                cue = _RULE.search(sentence)
                if not cue or sentence.rstrip().endswith('?'):
                    continue
                start = max(0, cue.start() - 60) if cue.end() > 300 else 0
                excerpt = checkpoint_state._clip(('… ' if start else '') + sentence[start:], 300)
                key = checkpoint_state._norm(excerpt)
                if key not in seen:
                    if _rules_full(constraints):
                        left_out = True
                        break
                    seen.add(key)
                    constraints.append({'text': excerpt, 'source': {'kind': 'user_message', 'id': ident}})
    except OSError:
        pass
    return left_out, list(reversed(recent)), list(reversed(constraints))


def previous_state(directory, session_id, cwd=None):
    """Carry constraints only across saves with the same session and project."""
    if not session_id or session_id == 'unknown':
        return {}
    try:
        paths = sorted(directory.glob(session_id + '-*.json'), key=lambda p: p.stat().st_mtime_ns, reverse=True)
        for path in paths:
            if path.is_symlink() or path.stat().st_size > 512 * 1024:
                continue
            data = json.loads(path.read_text(encoding='utf-8'))
            if data.get('session_id') == session_id and isinstance(data.get('task_state'), dict):
                owner = data.get('project_cwd')
                if bool(owner) != bool(cwd) or (owner and Path(owner) != Path(cwd)):
                    return {}
                return data['task_state']
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    return {}
