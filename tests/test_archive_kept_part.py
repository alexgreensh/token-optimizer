"""The useful-content check runs on the part the archive keeps, not on the whole answer.

Padding up to the 5 MB cut and the only value after it: the archive would hold padding,
so the host result stays, nothing is written and nothing is credited. Invented data.
Run: python3 -m pytest tests/test_archive_kept_part.py -v
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "token-optimizer" / "scripts"))
import archive_result as ar  # noqa: E402
import path_privacy  # noqa: E402
from test_archive_result_kept import CAP, SID, in_process  # noqa: E402,F401

VALUE = "the only value"


@pytest.mark.parametrize("body", [
    " " * (CAP + 1) + VALUE,
    " \n\t" * (CAP // 3 + 1) + VALUE,
    [{"type": "text", "text": "\n" * (CAP + 1)}, {"type": "text", "text": VALUE}],
    {"content": [{"type": "text", "text": " " * (CAP + 1) + VALUE}]},
    {"stdout": " " * (CAP + 1) + VALUE},
    {"error": "\n" * (CAP + 1) + VALUE},
], ids=["spaces", "mixed", "blocks", "content", "stdout-label", "error-label"])
def test_padding_up_to_the_cut_is_not_archived(in_process, tmp_path, body):  # noqa: F811
    assert in_process(body) == ("", None, [])
    assert not list((tmp_path / "tool-archive" / SID).glob("*"))


@pytest.mark.parametrize("body", [
    " " * (CAP - 1) + "x" + " " * 5_000,
    VALUE + " " * (CAP + 5_000),
    {"stdout": VALUE + " " * (CAP + 5_000)},
], ids=["last-kept-character", "value-first", "after-a-label"])
def test_kept_content_is_diagnostic_only_after_a_cut(in_process, body):  # noqa: F811
    out, kept, credited = in_process(body)
    assert not out and not credited
    if isinstance(body, str):
        assert kept[:CAP] == body[:CAP] and "TRUNCATED" in kept[CAP:]
    else:
        assert kept is None  # MCP stdout envelopes cannot be flattened losslessly


def test_padding_that_redaction_moves_the_value_into_is_judged_after_redaction(in_process, monkeypatch):  # noqa: F811
    # The check is on what is kept: redaction shrinks the padding and the value moves in.
    monkeypatch.setattr(ar, "_redact_credentials", lambda text, **kw: text.replace(" " * 1000, " "))
    out, kept, credited = in_process(" " * (CAP + 1) + VALUE)
    assert VALUE in kept and not out and not credited


@pytest.mark.parametrize("extra", [1, 262_000, 900_000], ids=["just-over", "near-the-ceiling", "over-the-ceiling"])
def test_the_codex_backfill_refuses_padding_too(extra):
    text = (" " * 1000 + "\n") * ((CAP + extra) // 1001 + 1) + VALUE
    with pytest.raises(ValueError):
        path_privacy.redact_for_archive(text, lambda t: t)


def test_the_codex_backfill_keeps_a_value_before_the_cut():
    assert path_privacy.redact_for_archive("x" + " " * (CAP + 5_000), lambda t: t)[0] == "x"
