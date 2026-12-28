"""URL-borne credential patterns for Token Optimizer.

The URL family of credential_patterns.CREDENTIAL_PATTERNS, kept in its own
module to keep credential_patterns.py under the repo's 1,000-line ratchet
(scripts/check_file_size.py). Spliced back at its exact original position by
credential_patterns, so global pattern order (and therefore redaction
behavior) is unchanged. Do not reorder.
"""

from __future__ import annotations

import re
from typing import List, Tuple

_VALUE = r"(?!-)(?!\[CREDENTIAL REDACTED:)(?:\"[^\"\n]*\"|'[^'\n]*'|[^\s\"']+)"
_P_VALUE = None
_A_VALUE = None
_LINE_STARTS = None


def _get_line_starts():
    global _P_VALUE, _A_VALUE, _LINE_STARTS
    if _LINE_STARTS is None:
        _P_VALUE = re.compile(r"(?<!\S)(?-i:-p)\s*" + _VALUE, re.I)
        _A_VALUE = re.compile(r"(?<!\S)(?-i:-a)\s+" + _VALUE, re.I)
        _LINE_STARTS = (
            (re.compile(r"sshpass\b", re.I), _P_VALUE),
            (re.compile(r"mariadb\b|mysql\s", re.I), _P_VALUE),
            (re.compile(r"redis-cli\b", re.I), _A_VALUE),
        )
    return _LINE_STARTS


def restore_placeholders(text, sentinel, placeholders):
    """`for ph in placeholders: text = text.replace(sentinel, ph, 1)`, in one pass.

    A sentinel inside a placeholder is the next one replaced, hence the stack. Text in
    brackets cannot join its neighbours into a sentinel; any other text takes the loop.
    """
    if any(b in sentinel for b in "[]") or not all(ph[:1] == "[" and ph[-1:] == "]" for ph in placeholders):
        for ph in placeholders:
            text = text.replace(sentinel, ph, 1)
        return text
    out, stack = [], [(text, 0)]
    for ph in placeholders:
        while stack:
            part, pos = stack.pop()
            hit = part.find(sentinel, pos)
            if hit != -1:
                out.append(part[pos:hit])
                stack += [(part, hit + len(sentinel)), (ph, 0)]
                break
            out.append(part[pos:])
    out += [part[pos:] for part, pos in reversed(stack)]
    return "".join(out)


class LinePattern:
    """The mysql, sshpass / mariadb -p and redis-cli -a patterns: the same matches, linear."""

    def __init__(self, full, name=r"(?:sshpass|redis-cli|mariadb)\b", flags: int = 0):
        self._full_spec = full if isinstance(full, str) else None
        self._full_flags = flags
        self._full_compiled = None if isinstance(full, str) else full
        self._name_spec = name
        self._name_compiled = None

    def _get_full(self):
        if self._full_compiled is None:
            self._full_compiled = re.compile(self._full_spec, self._full_flags)
        return self._full_compiled

    def _get_name(self):
        if self._name_compiled is None:
            self._name_compiled = re.compile(self._name_spec, re.I)
        return self._name_compiled

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        return getattr(self._get_full(), name)

    def finditer(self, text, pos=0):
        starts = _get_line_starts()
        name_re = self._get_name()
        full_re = self._get_full()
        flags = {}  # flag pattern -> start of its next hit, -1 for none
        eol = -1
        while True:
            m = name_re.search(text, pos)
            if m is None:
                return
            flag = next(f for name, f in starts if name.match(text, m.start()))
            pos = m.end()
            if flag not in flags or -1 < flags[flag] < pos:
                hit = flag.search(text, pos)
                flags[flag] = hit.start() if hit else -1
            if eol < pos:
                eol = text.find("\n", pos)
                eol = len(text) if eol == -1 else eol
            found = full_re.match(text, m.start()) if -1 < flags[flag] <= eol else None
            if found is not None:
                yield found
                pos = found.end()

    def search(self, text, pos=0):
        return next(self.finditer(text, pos), None)

    def sub(self, repl, text, count=0):
        out, last, n = [], 0, 0
        for m in self.finditer(text):
            out += (text[last:m.start()], repl(m) if callable(repl) else m.expand(repl))
            last, n = m.end(), n + 1
            if n == count:
                break
        return "".join(out) + text[last:] if out else text


class UserinfoPattern(LinePattern):
    """scheme://user:password@ : the same matches, linear."""
    _end = None

    def __init__(self, scheme: str, user: str):
        super().__init__(scheme + "://" + user + ":[^@\\s]+@", flags=re.I)
        self._head_spec = scheme + "://" + user + ":"
        self._head_compiled = None

    def finditer(self, text, pos=0):
        if UserinfoPattern._end is None:
            UserinfoPattern._end = re.compile(r"[@\s]")
        if self._head_compiled is None:
            self._head_compiled = re.compile(self._head_spec, re.I)
        end_re = UserinfoPattern._end
        head_re = self._head_compiled
        full_re = self._get_full()
        end = -1
        while True:
            m = head_re.search(text, pos)
            if m is None:
                return
            if end < m.end():
                hit = end_re.search(text, m.end())
                end = hit.start() if hit else len(text)
            found = None
            if m.end() < end < len(text) and text[end] == "@":
                found = full_re.match(text, m.start())
            pos = m.start() + 1 if found is None else found.end()
            if found is not None:
                yield found


# Pure-data specs in exact order; compiled lazily per pattern on first use.
URL_CREDENTIAL_SPECS = (
    ("Database URI", "userinfo", (r"(?:postgres|postgresql|mysql|mongodb|mongodb\+srv|redis)", r"[^:\s/]+"), ("://",)),
    ("HTTP basic auth URL", "userinfo", (r"https?", r"[^:\s/@]+"), ("://",)),
    ("HTTP token userinfo URL", "regex", (r"https?://[^:\s/@]{8,}@", re.I), ("://",)),
    ("URL auth param", "regex", (
        r"(?P<keep>[?&#;](?:authorization|access[_-]?token|refresh[_-]?token|client[_-]?secret"
        r"|session[_-]?token|id[_-]?token|api[_-]?key|sessionid|session|password|passwd|signature"
        r"|secret|bearer|token|auth|sig|pwd|key|jwt)=)(?!\[CREDENTIAL REDACTED:)[^&#;\s\"'<>]+",
        re.I,
    ), ("=",)),
)


def compile_url_spec(kind: str, args):
    if kind == "userinfo":
        return UserinfoPattern(*args)
    return re.compile(*args)


_URL_CREDENTIAL_PATTERNS_CACHE = None


def __getattr__(name: str):
    global _URL_CREDENTIAL_PATTERNS_CACHE
    if name == "URL_CREDENTIAL_PATTERNS":
        if _URL_CREDENTIAL_PATTERNS_CACHE is None:
            _URL_CREDENTIAL_PATTERNS_CACHE = [
                (label, compile_url_spec(kind, args))
                for label, kind, args, _ in URL_CREDENTIAL_SPECS
            ]
        return _URL_CREDENTIAL_PATTERNS_CACHE
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
