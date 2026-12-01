"""A raw map is refused when it holds a removed value in any punctuation, or one the
redactor would still hide; an ordinary map, placeholders included, is kept.

All data is invented. Run: python3 -m pytest tests/test_periphery_raw_map_check.py -v
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "token-optimizer" / "scripts"))
import credential_patterns as cp  # noqa: E402
from _measure import periphery_exposure as pe  # noqa: E402

TOKEN = "ghp_" + "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghij"


def _kept(raw, safe, map_text):
    class R:
        eligible, replacement_text = True, map_text
    return pe._raw_map_if_clean(Path("a.py"), raw, safe, "fallback", lambda p, content: R) is R


@pytest.mark.parametrize("shown", ["def f(v=<a-b-c>)", "def f(v=`A-B-C`)", "def f(v=x.a-b-c.y)"])
def test_a_short_punctuated_value_is_refused(shown):
    assert not _kept('k1="a-b-c", k2="secret123"', 'k1="[X]", k2="[Y]"', shown)


def test_a_secret_the_source_line_did_not_show_as_removed_is_refused():
    # What the map prints is not a slice of the source span: an unparsed literal.
    raw = 'A = "in"\nT = "gh" "p_" "%s"\n' % TOKEN[4:]
    safe = 'A = "[X]"\nT = "gh" "p_" "%s"\n' % TOKEN[4:]
    assert not _kept(raw, safe, f"T = '{TOKEN}'")


def test_a_map_the_redactor_refuses_to_read_is_refused(monkeypatch):
    monkeypatch.setattr(pe, "redact_for_cut", lambda text: None)
    assert not _kept('A = "zzqq"', 'A = "[X]"', "def f(v)")


_FORMS = ['X = "{p}"', "X = '{p}'", "{p}", "def f(token={p})", 'def connect(password="{p}", port=1)', "api_key: {p}",
          "Authorization: {p}", 'url = "https://host/?token={p}&a=1"', "# see {p} in docs", "{p}{p}", "export SECRET={p}",
          'x = {{"password": "{p}"}}', "mysql -u root -p{p}", "--token {p}", "Bearer {p}"]


@pytest.mark.parametrize("form", _FORMS)
def test_an_ordinary_map_holding_placeholders_is_kept(form):
    labels = [label for label, _ in cp.CREDENTIAL_PATTERNS] + ["mine", "env assignment"]
    for label in labels:
        shown = cp.redact_credentials(form.format(p=f"[CREDENTIAL REDACTED: {label}]"))
        assert _kept('Z = "zzqq"', 'Z = "[X]"', "def f(v)\n" + shown), (label, shown)


@pytest.mark.parametrize("form", _FORMS)
def test_a_placeholder_written_in_the_source_is_kept_as_it_is(form):
    # Not redacted first: text a project itself holds, for example its own tests or docs.
    refused = []
    for label, _ in cp.CREDENTIAL_PATTERNS:
        shown = form.format(p=f"[CREDENTIAL REDACTED: {label}]")
        if not _kept('Z = "zzqq"', 'Z = "[X]"', "def f(v)\n" + shown):
            refused.append(label)
    assert refused == []


@pytest.mark.parametrize("shown", ["def f(v): ...", "def login(user, password=None) -> bool", "class Token(Base):",
                                   "def handler_0(alpha, beta)", "    token: str = field(default=...)", "MAX_TOKENS = 4096",
                                   "def f(*args, **kw)"])
def test_an_ordinary_map_is_kept(shown):
    assert _kept('Z = "zzqq"', 'Z = "[X]"', shown)


@pytest.mark.parametrize("shown", [
    f"[CREDENTIAL REDACTED: {TOKEN}]", 'url = "https://host/?token=[CREDENTIAL REDACTED: JWT]Tr0ub4dor3xyz&a=1"',
    'url = "https://host/?token=Tr0ub4dor3xyz&a=1"', f"[CREDENTIAL REDACTED: JWT] {TOKEN}", f"{TOKEN} [CREDENTIAL REDACTED: JWT]",
    f"url = 'https://host/?token=[CREDENTIAL REDACTED: {TOKEN}]'"], ids=range(6))
def test_a_placeholder_in_the_map_never_hides_a_real_secret(shown):
    assert not _kept('Z = "zzqq"', 'Z = "[X]"', "def f(v)\n" + shown)
