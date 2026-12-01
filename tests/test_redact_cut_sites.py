"""Every cut of raw text happens after redaction, site by site. Secrets are assembled at runtime.

Run: python3 -m pytest tests/test_redact_cut_sites.py -v
"""
from __future__ import annotations

import json

import pytest

from test_checkpoint_task_state import m  # noqa: F401
from test_cursor_read_cache_redact_cut import structure_map

TOKEN = "ghp_" + "M1n2B3v4C5x6Z7l8K9j0H1g2F3d4S5a6P7o8"
PART = TOKEN[:12]


def _text(source, name):
    return structure_map.summarize_code_source(source, file_path=name).replacement_text


def _at(cut):
    """A line whose token starts 20 characters before `cut`."""
    return "w" * (cut - 21) + " " + TOKEN + " tail"


def test_docstring():
    assert PART not in structure_map._short_docstring(_at(119))


def test_docstring_secret_split_by_collapse():
    doc = "word\n\n   " * 10 + " " * 40 + "x" * 40 + " " + TOKEN + " tail " * 30
    assert PART not in structure_map._short_docstring(doc)


def test_js_signature():
    assert PART not in structure_map._normalize_js_ts_signature("function f(a = '" + _at(119)[16:] + "')")


def test_markdown_heading():
    assert PART not in _text("# " + _at(100) + "\n\ntext\n", "a.md")


@pytest.mark.parametrize("name,source,cap_key", [
    ("a.md", "".join("# h" + "w" * 90 + "\n" for _ in range(19)) + "# z " + TOKEN + "\n", "outline"),
    ("a.json", json.dumps({**{"k%02d" % i + "w" * 60: 1 for i in range(29)}, "x " + TOKEN: 1}), "key_tree"),
    ("a.yaml", "".join("k%02d" % i + "w" * 60 + ": 1\n" for i in range(29)) + "x " + TOKEN + ": 1\n", "key_tree"),
    ("a.toml", "".join("[s%02d" % i + "w" * 60 + "]\n" for i in range(14)) + "[x " + TOKEN + "]\n", "section_list"),
], ids=["md", "json", "yaml", "toml"])
def test_whole_outline_cap(monkeypatch, name, source, cap_key):
    full = len(_text(source, name))
    monkeypatch.setitem(structure_map.MAX_REPLACEMENT_CHARS_NON_CODE, cap_key, 10 ** 6)
    at = _text(source, name).index(TOKEN)
    monkeypatch.setitem(structure_map.MAX_REPLACEMENT_CHARS_NON_CODE, cap_key, at + 20)
    assert full and PART not in _text(source, name)


def test_digest_line_and_cap(monkeypatch):
    assert PART not in _text(_at(160) + "\nx\n", "a.unknown")
    source = "one " + TOKEN + "\ntwo\n"
    at = _text(source, "a.unknown").index(TOKEN)
    monkeypatch.setitem(structure_map.MAX_REPLACEMENT_CHARS, "digest", at + 20)
    assert PART not in _text(source, "a.unknown")


def test_tree_sitter_signature_import_and_name():
    ts = pytest.importorskip("structure_map_ts")
    assert PART not in ts._short_signature("f", "function f(a, " + _at(117)[14:] + ")")

    class Node:
        children, type = [], "x"
        start_byte, end_byte = 0, 120
    Node.text = _at(80).encode()
    Node.end_byte = len(Node.text)
    assert PART not in ts._node_name(Node(), Node.text)


def test_candidate_keys():
    import deterministic_candidates as dc
    km = dc._KeyMaker(dc.default_redactor())
    # The cut leaves 20 characters of the token, too few to match; a collapsed
    # secret before it moves that tail into the kept 60.
    assert PART not in km.generic("T", {"a": "x " * 20 + " " * 238 + " " + TOKEN + " z"})[0]
    assert PART not in km.command("w" * 7979 + " " + TOKEN + " z")[3]


def test_candidate_refusal_still_raises():
    import deterministic_candidates as dc

    def refuse(_text):
        raise RuntimeError("refused")
    with pytest.raises(RuntimeError):
        dc._KeyMaker(refuse).prompt("x")


def test_archive_backfill_and_summary_margins():
    """The margin is not a guarantee: many hidden secrets shrink the kept text."""
    import context_intel as ci
    big = "sk-" + "aB3d" * 1250
    text = (big + " ") * 2 + "w" * (56_000 - 2 * len(big) - 22) + " /srv/" + TOKEN + "/a.py"
    assert PART not in ci._summarize_output("Bash", text)


def test_clean_text_unchanged():
    long = "edited parser, ran 12 tests; " * 60
    assert structure_map._short_docstring(long) == " ".join(long.split())[:119] + "…"
    assert structure_map._short_docstring("short") == "short"
    assert "- " + long[:160] in _text(long + "\nx\n", "a.unknown")
    assert long[:100].strip() in _text("# " + long.strip() + "\n", "a.md")


def _provider(m):
    import _measure.continuity as c
    return c


def test_body_without_a_limit_is_whole_and_redacted(m):
    c = _provider(m)
    clean = "line of text\n" * 1000
    assert c._neutralize_recovered_body(clean, limit=None) == clean
    assert TOKEN not in c._neutralize_recovered_body(clean + TOKEN, limit=None)
    assert c._safe_recovered_scalar("a  b " * 3000, None) == " ".join(("a  b " * 3000).split())


def test_a_programming_error_leaves_a_trace_without_the_text(m, monkeypatch, capsys):
    import path_privacy
    import credential_patterns
    monkeypatch.setattr(path_privacy, "_TRACED", set(), raising=False)

    def broken(_text, **_k):
        raise TypeError("bad " + _text)
    monkeypatch.setattr(credential_patterns, "redact_credentials", broken)
    assert m[0]._neutralize_recovered_body("private words", limit=100) == ""
    assert m[0]._safe_recovered_scalar("private words", 100) == ""
    err = capsys.readouterr().err
    assert err.count("text withheld: TypeError") == 1 and "private words" not in err


def test_one_long_line_keeps_text_after_a_redaction():
    import path_privacy
    line = "start " + TOKEN + " " + "edited parser; " * 4000
    out = path_privacy.redact_for_cut(line, 4000)
    assert TOKEN not in out and len(out) > 4000 and "parser" in out


def test_digest_tail_of_a_key_file_shows_no_key_body():
    key = "-----BEGIN PRIVATE KEY-----\n" + "MIIEhG7x\n" * 40 + "-----END PRIVATE KEY-----\n"
    assert "MIIEhG7x" not in _text(key, "a.unknown")
