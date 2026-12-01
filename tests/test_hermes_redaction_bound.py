"""The HTTP userinfo pattern is bounded in the list given to Hermes, and only there.

Hermes runs registered patterns inside its own process, where no Token Optimizer
timeout applies, so none of them may be quadratic in a line's length. All data is
invented. Run: python3 -m pytest tests/test_hermes_redaction_bound.py -v
"""
from __future__ import annotations

import importlib.util
import os
import re
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "skills" / "token-optimizer" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import credential_patterns as cp  # noqa: E402
import hermes_tool_hooks as hooks  # noqa: E402

UNBOUNDED = r"https?://[^:\s/@]+:[^@\s]+@"
USER, PASSWORD = 256, 768


def _plugin_filter():
    spec = importlib.util.spec_from_file_location("to_hermes_bound_plugin", REPO / "hermes" / "__init__.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop(spec.name, None)
    return module._literal_prefix_ok


@pytest.fixture()
def registered(monkeypatch):
    """What Hermes receives: the exported list after the plugin's own filter."""
    monkeypatch.setattr(cp, "get_custom_patterns", lambda: [])
    accepted = _plugin_filter()
    return [p for p in hooks.run_redaction_patterns({})["patterns"] if accepted(p)]


def _http(registered):
    found = [p for p in registered if p.startswith("https?://") and ":[^@" in p]
    assert len(found) == 1
    return re.compile(found[0])


def test_hermes_never_gets_the_unbounded_pattern(registered):
    assert UNBOUNDED not in registered
    _http(registered)


def test_a_custom_copy_of_the_pattern_is_bounded_too(monkeypatch):
    monkeypatch.setattr(cp, "get_custom_patterns", lambda: [("mine", re.compile(UNBOUNDED))])
    assert UNBOUNDED not in hooks.run_redaction_patterns({})["patterns"]


def test_other_patterns_are_given_unchanged(registered):
    accepted = _plugin_filter()
    want = [p.pattern for p in cp.PATTERNS_ONLY if accepted(p.pattern) and p.pattern != UNBOUNDED]
    assert want and [p for p in registered if p != _http(registered).pattern] == list(dict.fromkeys(want))


@pytest.mark.parametrize("unit", ["http://u:", "https://u:", "http://u:" * 85 + " ", "http://" + "u" * 256 + ":",
                                  "mysql x ", "sshpass x ", "redis://u:"])
def test_no_registered_pattern_is_quadratic(registered, unit):
    # The unbounded form needs several seconds here; the bounded one about a tenth of one.
    text = unit * (120_000 // len(unit))
    compiled = [re.compile(p) for p in registered]
    start = time.perf_counter()
    for pattern in compiled:
        pattern.sub("x", text)
    assert time.perf_counter() - start < 2


@pytest.mark.parametrize("line", [
    "http://u:p@[::1]:80/", "https://u:p@$HOST/x", "https://u:p@{host}/x", "https://u:p@/x", "https://u:p@",
    "see https://user:S3cret@example.com/x ok", "http://u:a:b/c?d@host", "http://u:http://v:p@host",
    "http://host:80/path", "http://u:p host", "http://u:@host", "https://u/x:p@host",
    "http://" + "u" * USER + ":p@[::1]", "http://u:" + "p" * PASSWORD + "@[::1]",
], ids=range(14))
def test_same_spans_as_the_unbounded_form(registered, line):
    assert [m.span() for m in _http(registered).finditer(line)] == [m.span() for m in re.finditer(UNBOUNDED, line)]


@pytest.mark.parametrize("line", ["http://" + "u" * (USER + 1) + ":p@[::1]", "http://u:" + "p" * (PASSWORD + 1) + "@[::1]"],
                         ids=["user", "password"])
def test_past_the_bound_hermes_does_not_match_as_the_docs_say(registered, line):
    assert not _http(registered).search(line)
    for rel in ("docs/hermes-parity.md", "hermes/README.md"):
        text = (REPO / rel).read_text(encoding="utf-8")
        assert f"{USER} characters" in text and f"{PASSWORD} characters" in text


@pytest.mark.parametrize("line", ["http://" + "u" * 5000 + ":pw@[::1]/", "http://u:" + "p" * 5000 + "@host/"], ids=["user", "password"])
def test_the_python_redactor_is_still_unbounded(line):
    assert dict(cp.CREDENTIAL_PATTERNS)["HTTP basic auth URL"].pattern == UNBOUNDED
    safe = cp.redact_credentials(line)
    assert "pw" not in safe and "pppp" not in safe and "[CREDENTIAL REDACTED: HTTP basic auth URL]" in safe
