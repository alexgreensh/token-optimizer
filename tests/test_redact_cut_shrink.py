"""A bounded cut must not let a straddling secret move into the kept prefix.

Redaction shrinks text (and the scalar path collapses whitespace), so a secret
cut at the edge of the redacted window could land inside the kept prefix with
too little left to match its pattern. Secrets are assembled at runtime.
Run: python3 -m pytest tests/test_redact_cut_shrink.py -v
"""
from __future__ import annotations

import pytest

from test_checkpoint_task_state import m  # noqa: F401
from test_cursor_read_cache_redact_cut import _summary, rc, structure_map

TOKEN = "ghp_" + "M1n2B3v4C5x6Z7l8K9j0H1g2F3d4S5a6P7o8"
HEAD = TOKEN[:20]
JWT = "eyJ" + "hG7x" * 400 + "." + "Qz9w" * 400 + "." + "Kp3r" * 400
BIG = "sk-" + "aB3d" * 1250  # 5,003 characters, hidden as one short placeholder
EDGE = 6000


def _shrinking(limit, secret, keep):
    """Two big secrets, then `secret` with `keep` characters before limit + EDGE."""
    head = BIG + " " + BIG[:2000] + " "
    return head + "w" * (limit + EDGE - len(head) - keep - 1) + " " + secret + " tail"


def _pad_lines(size):
    line = "def f(): pass\n"
    return line * (size // len(line) + 1)


def test_body_short_secret_at_the_old_edge(m):
    mod = m[0]
    out = mod._neutralize_recovered_body(_shrinking(4000, TOKEN, 20), limit=4000)
    assert HEAD not in out and TOKEN[4:12] not in out


def test_body_long_jwt_is_beyond_any_512_guard(m):
    mod = m[0]
    out = mod._neutralize_recovered_body(_shrinking(4000, JWT, 1500), limit=4000)
    assert "hG7x" not in out and "Qz9w" not in out


def test_body_pem_before_the_edge(m):
    mod = m[0]
    pem = "-----BEGIN PRIVATE KEY-----\n" + "MIIE" * 2000 + "\n-----END PRIVATE KEY-----\n"
    body = pem + "w" * (4000 + EDGE - len(pem) - 20) + TOKEN + "\nrest"
    out = mod._neutralize_recovered_body(body, limit=4000)
    assert HEAD not in out and TOKEN[4:12] not in out and "MIIE" not in out


def test_body_quoted_value_across_the_edge(m):
    mod = m[0]
    value = "correct horse battery " * 60
    text = _shrinking(4000, '--password "' + value + '"', 600)
    assert "horse battery" not in mod._neutralize_recovered_body(text, limit=4000)


@pytest.mark.parametrize("secret,keep", [(TOKEN, 20), (JWT, 1500)], ids=["token", "jwt"])
def test_scalar_secret_after_collapsed_spaces(m, secret, keep):
    mod = m[0]
    out = mod._safe_recovered_scalar("x" + " " * (200 + EDGE - keep - 1) + secret, 200)
    assert secret[:8] not in out and secret[:20] not in out


def test_scalar_secret_after_hidden_secrets(m):
    mod = m[0]
    out = mod._safe_recovered_scalar((BIG[:3000] + " ") * 2 + " " * 178 + TOKEN, 200)
    assert TOKEN[4:12] not in out


def test_map_secret_at_the_old_edge(monkeypatch, tmp_path):
    text = _shrinking(2000, TOKEN, 20)
    monkeypatch.setattr(structure_map, "summarize_code_file", lambda _p: _summary(text))
    msg = rc._structure_message(str(tmp_path / "a.py"))
    assert msg and HEAD not in msg and TOKEN[4:12] not in msg


# One line longer than any window that is affordable to redact. Each of these has
# no line end to stop at, so only text that cannot be part of a secret may stay.
@pytest.mark.parametrize("value", [
    "eyJ" + "hG7x" * 20000,                                  # JWT, first segment never ends
    "https://user:" + "hG7x" * 20000,                        # userinfo, the @ is out of sight
    "https://" + "hG7x" * 20000,
    '--password "' + "hG7x horse " * 8000,                   # quote never closes in sight
    "--password '" + "hG7x horse " * 8000,
    'API_KEY="' + "hG7x horse " * 8000,
], ids=["jwt", "basic-auth", "userinfo", "dquote", "squote", "assignment"])
def test_one_endless_line_never_shows_the_secret(m, value):
    mod = m[0]
    tail = value + '" \' @host.example .' + "a" * 12 + "." + "b" * 12
    assert "hG7x" not in mod._neutralize_recovered_body("run " + tail, limit=4000)
    assert "hG7x" not in mod._safe_recovered_scalar("run " + tail, 200)


def test_one_endless_line_with_hidden_secrets_before_the_edge(m):
    mod = m[0]
    for pad in range(0, 60, 4):
        text = (BIG + " ") * 12 + "w" * pad + " " + (TOKEN + " ") * 3000
        out = mod._neutralize_recovered_body(text, limit=4000)
        assert TOKEN[4:12] not in out and "aB3d" not in out


def test_a_custom_pattern_over_lines_is_seen_whole(m, monkeypatch, tmp_path):
    import credential_patterns
    mod = m[0]
    cfg = tmp_path / "redact-patterns.json"
    cfg.write_text('{"patterns": ["ACME-OPEN[^#]{1,9000}#"]}', encoding="utf-8")
    monkeypatch.setenv(credential_patterns.CUSTOM_PATTERNS_FILE_ENV, str(cfg))
    credential_patterns.reset_custom_patterns_cache()
    try:
        assert credential_patterns.get_custom_patterns()
        body = "x\n" * 1500 + "ACME-OPEN\n" + "hG7x\n" * 1750 + "#\nrest"
        assert "hG7x" not in mod._neutralize_recovered_body(body, limit=4000)
    finally:
        credential_patterns.reset_custom_patterns_cache()


@pytest.mark.parametrize("text", [
    "- edited parser, ran 12 tests\n" * 10,
    "- edited parser, ran 12 tests\n" * 2000,
    "- edited parser, ran 12 tests\n" * 34000,
    "edited parser, ran 12 tests; " * 350,
    "edited parser, ran 12 tests; " * 3000,          # one 87 KB line
    'he said "so" and it\'s fine, ' * 3000,
], ids=["short", "60KB", "1MB", "10KB-line", "87KB-line", "quotes"])
def test_clean_text_is_byte_identical(m, text):
    mod = m[0]
    for limit in (800, 1500, 4000):
        cut = text if len(text) <= limit else text[:limit] + "\n[... truncated]"
        assert mod._neutralize_recovered_body(text, limit=limit) == cut
    for limit in (12, 60, 200, 400):
        assert mod._safe_recovered_scalar(text, limit) == " ".join(text.split())[:limit]


def test_clean_map_is_byte_identical(monkeypatch, tmp_path):
    import read_cache
    text = _pad_lines(12000)
    cut = text[:2000] + "\n[truncated: structure map exceeds budget]"
    monkeypatch.setattr(structure_map, "summarize_code_file", lambda _p: _summary(text))
    assert rc._structure_message(str(tmp_path / "a.py")) == read_cache._build_structure_message(
        str(tmp_path / "a.py"), _summary(cut), max(1, len(cut) // 4))


def test_redactor_never_gets_an_unbounded_text(m, monkeypatch):
    """A hostile one-line body is quadratic in two patterns: the input stays capped."""
    import credential_patterns
    mod, sizes = m[0], []
    real = credential_patterns.redact_credentials
    monkeypatch.setattr(credential_patterns, "redact_credentials",
                        lambda t, **k: sizes.append(len(t)) or real(t, **k))
    mod._neutralize_recovered_body("w " * 500000, limit=4000)
    assert sizes and max(sizes) < 4000 + 2 * EDGE + 100
