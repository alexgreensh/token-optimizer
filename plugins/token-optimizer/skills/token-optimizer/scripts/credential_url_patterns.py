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
_P_VALUE = re.compile(r"(?<!\S)(?-i:-p)\s*" + _VALUE, re.I)
_A_VALUE = re.compile(r"(?<!\S)(?-i:-a)\s+" + _VALUE, re.I)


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
    """The mysql, sshpass / mariadb -p and redis-cli -a patterns: the same matches, linear.

    Run alone, the pattern rescans the rest of the line from every command name.
    Here the next flag that has a value is found once and reused by every name
    before it, and the pattern itself runs only where it is known to match, so
    the Match objects are its own. Other attributes are the wrapped pattern's.
    """
    _starts = ((re.compile(r"sshpass\b", re.I), _P_VALUE), (re.compile(r"mariadb\b|mysql\s", re.I), _P_VALUE),
               (re.compile(r"redis-cli\b", re.I), _A_VALUE))

    def __init__(self, full: "re.Pattern[str]", name=r"(?:sshpass|redis-cli|mariadb)\b"):
        self._full = full
        self._name = re.compile(name, re.I)

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        return getattr(self._full, name)

    def finditer(self, text, pos=0):
        flags = {}  # flag pattern -> start of its next hit, -1 for none
        eol = -1
        while True:
            m = self._name.search(text, pos)
            if m is None:
                return
            flag = next(f for name, f in self._starts if name.match(text, m.start()))
            pos = m.end()
            if flag not in flags or -1 < flags[flag] < pos:
                hit = flag.search(text, pos)
                flags[flag] = hit.start() if hit else -1
            if eol < pos:
                eol = text.find("\n", pos)
                eol = len(text) if eol == -1 else eol
            found = self._full.match(text, m.start()) if -1 < flags[flag] <= eol else None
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
    """scheme://user:password@ : the same matches, linear. Every scheme used to scan to
    the next "@" or space by itself; here that position is found once and reused."""
    _end = re.compile(r"[@\s]")

    def __init__(self, scheme: str, user: str):
        super().__init__(re.compile(scheme + "://" + user + ":[^@\\s]+@", re.I))
        self._head = re.compile(scheme + "://" + user + ":", re.I)

    def finditer(self, text, pos=0):
        end = -1
        while True:
            m = self._head.search(text, pos)
            if m is None:
                return
            if end < m.end():
                hit = self._end.search(text, m.end())
                end = hit.start() if hit else len(text)
            found = None
            if m.end() < end < len(text) and text[end] == "@":
                found = self._full.match(text, m.start())
            pos = m.start() + 1 if found is None else found.end()
            if found is not None:
                yield found


# (label, compiled_regex) pairs, in the exact order they held inside
# credential_patterns.CREDENTIAL_PATTERNS.
URL_CREDENTIAL_PATTERNS: List[Tuple[str, "re.Pattern[str]"]] = [
    ("Database URI",            UserinfoPattern(r"(?:postgres|postgresql|mysql|mongodb|mongodb\+srv|redis)", r"[^:\s/]+")),
    ("HTTP basic auth URL",     UserinfoPattern(r"https?", r"[^:\s/@]+")),
    # Token-only userinfo (https://TOKEN@host): how git embeds PATs in remote
    # URLs (https://ghp_xxx@github.com/org/repo). No colon, so the basic-auth
    # shape above misses it. The 8-char floor keeps ordinary short usernames
    # out; userinfo on an http(s) URL is almost never benign (G1).
    ("HTTP token userinfo URL", re.compile(r"https?://[^:\s/@]{8,}@", re.I)),
    # Credentials passed as URL query/matrix parameters OR OAuth-implicit-flow
    # fragment params (e.g. ?token=..., ?api_key=..., ;password=..., #access_token=...).
    # The named `keep` group captures the "?name="/"#name=" prefix so redaction
    # preserves the parameter name and blanks only the value (see redact_credentials).
    # The value class stops at the next delimiter (& # ; whitespace quote < >) but
    # otherwise matches EVERYTHING — including brackets — so a secret that itself
    # contains a `[` (common in passwords) is redacted whole, not leaked past the
    # bracket. To still avoid re-wrapping an already-inserted "[CREDENTIAL REDACTED:
    # ...]" placeholder (when the value is itself another credential shape an earlier
    # pattern redacted, e.g. ?token=<Bearer ...>), a negative lookahead skips a value
    # that begins with the placeholder rather than excluding brackets from real values.
    ("URL auth param",          re.compile(
        r"(?P<keep>[?&#;](?:authorization|access[_-]?token|refresh[_-]?token|client[_-]?secret"
        r"|session[_-]?token|id[_-]?token|api[_-]?key|sessionid|session|password|passwd|signature"
        r"|secret|bearer|token|auth|sig|pwd|key|jwt)=)(?!\[CREDENTIAL REDACTED:)[^&#;\s\"'<>]+",
        re.I,
    )),
]
