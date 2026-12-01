"""All related files of one Read share one redaction budget, counted in bytes.

The Read hook waits for this work. A file that does not fit is left out, unredacted
and unparsed; smaller ones after it still get in. Invented data.
Run: python3 -m pytest tests/test_periphery_read_budget.py -v
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "token-optimizer" / "scripts"))
import structure_map  # noqa: E402
from _measure import periphery_exposure as pe  # noqa: E402

LIMIT = pe.MAX_RELATED_BYTES


class _Map:
    eligible, replacement_type = True, "signatures"

    def __init__(self, text):
        self.replacement_text = text


@pytest.fixture()
def counted(monkeypatch):
    seen = []
    real = pe.redact_for_cut
    monkeypatch.setattr(pe, "redact_for_cut", lambda t: seen.append(len(t.encode("utf-8", "replace"))) or real(t))
    return seen


def _files(tmp_path, *sizes):
    out = []
    for i, size in enumerate(sizes):
        p = tmp_path / f"n{i}.py"
        p.write_bytes((b"x = 1\n" * (size // 6 + 1))[:size])
        out.append(str(p))
    return out


def _build(paths, summarize):
    shown = []
    return pe.build(paths, structure_map.PERIPHERY_MAX_FILES, structure_map.PERIPHERY_BUDGET_CHARS, summarize, shown), shown


@pytest.mark.parametrize("text", ["def f(v)", ""], ids=["with-a-map", "no-map-to-show"])
def test_eight_400_kb_neighbours_redact_one_budget(tmp_path, counted, text):
    _build(_files(tmp_path, *[LIMIT] * 8), lambda p, content: _Map(text))
    assert sum(counted) <= LIMIT, f"{sum(counted):,} bytes redacted"


def test_a_file_that_does_not_fit_is_left_out_and_a_smaller_one_still_gets_in(tmp_path, counted):
    paths = _files(tmp_path, LIMIT - 1000, 2000, 900)
    block, shown = _build(paths, lambda p, content: _Map("def f(v)"))
    assert shown == [paths[0], paths[2]] and "n1.py" not in block
    assert counted == [LIMIT - 1000, 900]


def test_a_file_left_out_is_not_summarized(tmp_path):
    parsed = []
    _build(_files(tmp_path, LIMIT, LIMIT), lambda p, content: parsed.append(p.name) or _Map("def f(v)"))
    assert parsed == ["n0.py"]


def test_a_file_the_redactor_refused_still_used_its_share(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(pe, "redact_for_cut", lambda t: seen.append(len(t)))
    assert _build(_files(tmp_path, *[LIMIT] * 8), lambda p, content: _Map("x")) == ("", [])
    assert sum(seen) <= LIMIT


def test_a_file_that_grew_after_its_size_was_checked_is_left_out(tmp_path, counted, monkeypatch):
    (path,) = _files(tmp_path, LIMIT * 3)
    real = Path.stat

    class Small:
        st_size = 10
        st_mode = 0o100644
    monkeypatch.setattr(Path, "stat", lambda self, **k: Small if str(self) == path else real(self, **k))
    assert _build([path], lambda p, content: _Map("def f(v)"))[1] == []
    assert sum(counted) <= LIMIT


def test_the_raw_map_check_counts_too(tmp_path, counted):
    # Every file falls back to the raw map, whose text is redacted again.
    paths = []
    for i in range(8):
        p = tmp_path / f"r{i}.py"
        p.write_text('password = "hunter2hunter2"\n' + "x = 1\n" * 100)
        paths.append(str(p))

    def summarize(p, content):
        # It shows the removed value, so it is refused and the next file is tried.
        m = _Map("y = 2\n" * 30_000 + "hunter2hunter2" if "hunter2" in content else "")
        m.eligible = "hunter2" in content
        return m
    _build(paths, summarize)
    assert sum(counted) <= LIMIT, f"{sum(counted):,} bytes redacted"


def test_placeholders_in_a_raw_map_count_too(tmp_path, counted):
    p = tmp_path / "r.py"
    p.write_text('password = "hunter2hunter2"\n' + "x = 1\n" * 100)
    held = " ".join(f"[CREDENTIAL REDACTED: mine {i}]" for i in range(9_000))

    def summarize(path, content):
        m = _Map(held if "hunter2" in content else "")
        m.eligible = "hunter2" in content
        return m
    _build([str(p)], summarize)
    assert sum(counted) <= LIMIT, f"{sum(counted):,} bytes redacted"


@pytest.mark.parametrize("data", [b"a = 1\r\nb = 2\rc = 3\n", "n = 'hé'\n".encode(), b"n = '\xff\xfe'\n", b""],
                         ids=["line-ends", "utf8", "not-utf8", "empty"])
def test_the_text_is_what_read_text_gave(tmp_path, data):
    p = tmp_path / "t.py"
    p.write_bytes(data)
    got = []
    _build([str(p)], lambda path, content: got.append(content) or _Map("def f(v)"))
    assert got == [p.read_text(encoding="utf-8", errors="replace")]


def test_one_file_of_the_full_size_is_still_shown(tmp_path):
    paths = _files(tmp_path, LIMIT)
    assert _build(paths, lambda p, content: _Map("def f(v)"))[1] == paths


def test_eight_small_neighbours_are_as_before(tmp_path):
    paths = _files(tmp_path, *[4_000] * 8)
    assert _build(paths, lambda p, content: _Map("def f(v)"))[1] == paths[:structure_map.PERIPHERY_MAX_FILES]
