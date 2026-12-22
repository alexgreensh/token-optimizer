#!/usr/bin/env python3
"""Blank the comments, strings, templates and regexes of JS/TS source.

The outline finds top-level functions by counting braces, so one brace or
backtick that is really text (``/\\{(\\w+)/g``, ``/`/``) would hide every function
after it. Every character is replaced one for one, so lines and columns stay put.
"""
from __future__ import annotations

import re

_KEEP_LINES = re.compile(r"[^\n\r\x0b\x0c\x1c-\x1e\x85\u2028\u2029]")
_TOKEN = re.compile(
    r"(?P<space>\s+)|(?P<word>[\w$]+)"
    r"|(?P<comment>//[^\n]*|/\*(?:[^*]|\*(?!/))*(?:\*/)?)"
    r"|(?P<string>'(?:[^'\\\n]|\\[\s\S])*'?|\"(?:[^\"\\\n]|\\[\s\S])*\"?)"
    r"|(?P<other>[\s\S])"
)
# Outside a template, everything up to the next slash or quote is plain code.
_PLAIN = re.compile(r"[^/'\"`]+")
_LAST_TOKEN = re.compile(r"(?:=>|\+\+|--|[\w$]+|\S)\Z")
_TEMPLATE_TEXT = re.compile(r"(?:[^`\\$]+|\\[\s\S]|\$(?!\{))*")
# Length-bounded, so a minified line full of slashes stays linear.
_REGEX = re.compile(r"/(?![*/>])(?:[^\\/\[\n]|\\[^\n]|\[(?:[^\]\\\n]|\\[^\n]){0,400}\]){1,1000}/[A-Za-z]*")
_VALUE_FOLLOWS = frozenset((
    "return", "typeof", "case", "in", "of", "delete", "void", "throw", "new", "else",
    "do", "instanceof", "yield", "await", "default",
))
_REGEX_AFTER = frozenset("(,=:[!&|?{;+-*%^~")


def _regex_can_start(previous: str, new_line: bool) -> bool:
    """A slash is a regex where a value is expected and a division after one."""
    if not previous or previous in _VALUE_FOLLOWS or previous == "=>":
        return True
    if previous in ("++", "--"):
        return False
    return previous[-1] in _REGEX_AFTER or (new_line and previous == "}")


def strip_comments_and_strings(source: str) -> str:
    def blank(text: str) -> str:
        return _KEEP_LINES.sub(" ", text)

    out = []
    # One brace depth per open ``${``; None marks template text around it.
    stack = []
    previous, new_line = "", True
    at, end = 0, len(source)
    while at < end:
        if stack and stack[-1] is None:
            stop = _TEMPLATE_TEXT.match(source, at).end()
            if source.startswith("${", stop):
                stack.append(0)
                previous, stop = "(", stop + 2
            elif stop < end:
                stack.pop()
                previous, stop = "`", stop + 1
            out.append(blank(source[at:stop]))
            at = stop
            continue
        plain = None if stack else _PLAIN.match(source, at)
        if plain:
            run = plain.group()
            out.append(run)
            at += len(run)
            code = run.rstrip()
            if code:
                previous = _LAST_TOKEN.search(code[-40:]).group()
            new_line = "\n" in run[len(code):] or (new_line and not code)
            continue
        match = _TOKEN.match(source, at)
        kind, text = match.lastgroup, match.group()
        if text == "/" and _regex_can_start(previous, new_line):
            regex = _REGEX.match(source, at)
            if regex:
                kind, text = "regex", regex.group()
        at += len(text)
        if kind in ("space", "comment"):
            new_line = new_line or "\n" in text
            out.append(text if kind == "space" else blank(text))
            continue
        hidden = bool(stack) or kind in ("string", "regex")
        if kind != "other":
            previous = text if kind == "word" else "`"
        elif text == "`":
            stack.append(None)
            hidden = True
        else:
            if stack:
                if text == "{":
                    stack[-1] += 1
                elif text == "}":
                    stack[-1] -= 1
                    if stack[-1] < 0:
                        stack.pop()
            pair = previous + text
            previous = pair if pair in ("=>", "++", "--") else text
        new_line = False
        out.append(blank(text) if hidden else text)
    return "".join(out)


def braces_balance(clean: str) -> bool:
    """False when the depth count went wrong, so an outline may miss symbols."""
    depth = 0
    for char in re.findall(r"[{}]", clean):
        depth += 1 if char == "{" else -1
        if depth < 0:
            return False
    return depth == 0
