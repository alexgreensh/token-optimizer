"""Placeholders are put back in one pass, with the output of the old loop.

The old loop called text.replace(sentinel, placeholder, 1) once per placeholder and
copied the whole text each time. Proved by counts, not seconds. All data is invented.
Run: python3 -m pytest tests/test_redact_restore_linear.py -v
"""
from __future__ import annotations

import random
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "token-optimizer" / "scripts"))
import credential_patterns as cp  # noqa: E402

S = "\x00\x01REDACTED0123456789abcdef\x00\x01"


def _old(text, sentinel, placeholders):
    for ph in placeholders:
        text = text.replace(sentinel, ph, 1)
    return text


def _restore():
    from credential_url_patterns import restore_placeholders
    return restore_placeholders


def test_the_number_of_replace_calls_does_not_grow_with_the_placeholders():
    def calls(n):
        seen = []

        def prof(frame, event, arg):
            if event == "c_call" and arg.__name__ == "replace" and frame.f_code.co_name in ("redact_credentials", "restore_placeholders"):
                seen.append(1)
        text = "x [CREDENTIAL REDACTED: JWT] y\n" * n
        sys.setprofile(prof)
        try:
            out = cp.redact_credentials(text)
        finally:
            sys.setprofile(None)
        assert out == text
        return len(seen)
    assert calls(400) == calls(4)


class _Counting(str):
    """Counts the characters each find or split may look at."""
    looked = 0

    def find(self, sub, start=0, *rest):
        i = str.find(self, sub, start, *rest)
        _Counting.looked += (len(self) if i < 0 else i + len(sub)) - start
        return i


def test_the_text_is_searched_once_however_many_placeholders_there_are():
    restore = _restore()
    for n in (10, 2000):
        text = _Counting(("a" * 20 + S) * n)
        _Counting.looked = 0
        assert restore(text, S, ["[p]"] * n) == ("a" * 20 + "[p]") * n
        assert 0 < _Counting.looked <= len(text) + len(S)


@pytest.mark.parametrize("text,phs", [
    ("", []), ("no sentinel", []), ("no sentinel", ["[a]"]), (S, []), (S, ["[a]"]),
    (f"a{S}b{S}c", ["[1]"]), (f"a{S}b", ["[1]", "[2]", "[3]"]), (S + S, ["[1]", "[2]"]),
    (f"a{S}b{S}c", [f"[x{S}y]", "[2]", "[3]"]), (f"a{S}b{S}c", [f"[{S}{S}]", f"[{S}]", "[3]"]),
    (f"a{S}b", [f"[{S}]", f"[{S}]", f"[{S}]"]), (f"{S}{S[2:]}", ["[1]", "[2]"]), (f"a{S}b{S}", [S, S, "[z]"]),
    (f"a{S}b", [""]), (f"{S[:5]}{S}{S[5:]}", ["", "[2]"]), (f"{S[:5]}{S}{S[5:]}", [S[5:], "[2]"]),
], ids=range(16))
def test_edge_cases_equal_the_old_loop(text, phs):
    assert _restore()(text, S, list(phs)) == _old(text, S, phs)


def test_random_inputs_equal_the_old_loop():
    restore, rnd = _restore(), random.Random(7)
    short = "\x00\x01R\x00\x01"  # overlaps itself, so pieces can join into a sentinel
    inner = [short, "\x00\x01", "R", "\x00", "\x01", "R\x00\x01", "\x00\x01R", "a", "[", "]"]
    nested = 0
    for _ in range(60_000):
        text = "".join(rnd.choice(inner) for _ in range(rnd.randint(0, 8)))
        phs = ["".join(rnd.choice(inner) for _ in range(rnd.randint(0, 4))) for _ in range(rnd.randint(0, 5))]
        if rnd.random() < 0.6:
            phs = [f"[{p}]" for p in phs]
        nested += any(short in p for p in phs)
        assert restore(text, short, phs) == _old(text, short, phs), (text, phs)
    assert nested > 5_000


def test_redaction_still_hides_and_restores_side_by_side():
    token = "ghp_" + "Q7r8T9u0V1w2X3y4Z5a6B7c8D9e0F1g2H3i4"
    text = f"[CREDENTIAL REDACTED: JWT] {token} [CREDENTIAL REDACTED: {token}] [CREDENTIAL REDACTED: Bearer token]"
    out = cp.redact_credentials(text)
    assert "Q7r8" not in out and out.count("[CREDENTIAL REDACTED:") == 4
    assert out.startswith("[CREDENTIAL REDACTED: JWT] ") and out.endswith("[CREDENTIAL REDACTED: Bearer token]")
