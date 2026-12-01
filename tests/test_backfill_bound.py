"""The Codex backfill redacts a bounded amount of text per output and per run.

It runs inside the Stop hook, before the checkpoint is written. Proved by the number
of characters handed to the redactor. All data is invented.
Run: python3 -m pytest tests/test_backfill_bound.py -v
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "token-optimizer" / "scripts"))
import archive_result  # noqa: E402
import credential_patterns as cp  # noqa: E402
import measure  # noqa: E402
import session_store  # noqa: E402

CAP = 5_242_880
CEILING = CAP + 262_144
TOKEN = "ghp_" + "Q7r8T9u0V1w2X3y4Z5a6B7c8D9e0F1g2H3i4"


@pytest.fixture()
def backfill(tmp_path, monkeypatch):
    monkeypatch.setattr(session_store, "SessionStore", lambda sid: None)
    monkeypatch.setattr(measure, "_use_codex_session_adapter", lambda *a: True)
    monkeypatch.setattr(measure, "_archive_dir_for_session", lambda sid: tmp_path / "arch")
    monkeypatch.setattr(cp, "get_custom_patterns", lambda: [])
    fake = tmp_path / "rollout.jsonl"
    fake.write_text("{}\n", encoding="utf-8")
    seen = []
    real = cp.redact_credentials

    def counting(text, **kw):
        seen.append(len(text))
        return real(text, **kw)
    monkeypatch.setattr(cp, "redact_credentials", counting)

    def run(*bodies):
        monkeypatch.setattr(measure.codex_session, "iter_tool_outputs", lambda *a, **k: [
            {"tool_use_id": f"call_{i}", "tool_name": "shell", "tool_type": "codex", "command_or_path": "demo",
             "output": body, "timestamp": "2026-11-30T00:00:00Z"} for i, body in enumerate(bodies)])
        seen.clear()
        measure._codex_backfill_tool_archive(filepath=str(fake), session_id="sess-bound")
        entries = {}
        for i in range(len(bodies)):
            p = tmp_path / "arch" / f"call_{i}.json"
            if p.exists():
                entries[i] = json.loads(p.read_text(encoding="utf-8"))
        return entries, seen
    return run


def test_the_ceiling_is_archive_results():
    import path_privacy
    assert path_privacy.ARCHIVE_CEILING == archive_result._STDIN_MAX_BYTES == CEILING
    assert archive_result._ARCHIVE_MAX_SIZE == CAP


def test_an_output_over_the_ceiling_is_cut_at_a_line_end_before_redaction(backfill):
    entries, seen = backfill("abcdefghij\n" * 800_000)  # 8.8 MB
    assert max(seen) <= CEILING
    kept = entries[0]["response"]
    assert kept[:CAP] == ("abcdefghij\n" * 800_000)[:CAP] and "truncated by Token Optimizer" in kept[CAP:]


def test_one_unbroken_line_over_the_ceiling_is_left_alone(backfill):
    entries, seen = backfill("abcdefgh," * 800_000, "ordinary output\n" * 400)
    assert max(seen) <= CEILING and 0 not in entries and 1 in entries


@pytest.mark.parametrize("size", [CAP + 1, CEILING - 1, CEILING])
def test_an_unbroken_line_up_to_the_ceiling_is_still_archived(backfill, size):
    body = ("abcdefgh," * (size // 9 + 1))[:size]
    entries, _ = backfill(body)
    assert entries[0]["response"][:CAP] == body[:CAP]


@pytest.mark.parametrize("at", [CAP - 1, CAP - 18, CAP - 39, CEILING - 1, CEILING - 18, CEILING - 39])
def test_a_secret_across_either_cut_never_survives(backfill, at):
    line = "abcdefghij\n"
    body = line * (at // len(line)) + "x" * (at % len(line) - 1) + " " + TOKEN + "\n" + line * 400_000
    # Enough hidden secrets before it to pull the edge of the bounded text into the kept part.
    entries, seen = backfill(("AWS " + TOKEN + "\n") * 14_000 + body, body)
    assert entries and max(seen) <= CEILING
    for e in entries.values():
        assert "Q7r8" not in e["response"] and "ghp_" not in e["response"]


def test_a_key_block_across_the_ceiling_never_survives(backfill):
    key_line = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASC\n"
    head = "abcdefghij\n" * ((CEILING - 20_000) // 11)
    body = ("AWS " + TOKEN + "\n") * 14_000 + head[616_000:] + "-----BEGIN PRIVATE KEY-----\n" + key_line * 4_000 + "-----END PRIVATE KEY-----\n"
    entries, _ = backfill(body + "tail\n" * 200_000)
    assert 0 in entries and "MIIEvQIB" not in entries[0]["response"]


def test_a_custom_rule_sees_everything_or_nothing_is_kept(backfill, monkeypatch):
    import re
    monkeypatch.setattr(cp, "get_custom_patterns", lambda: [("mine", re.compile(r"BEGIN.*?END", re.S))])
    entries, seen = backfill("abcdefghij\n" * 800_000)
    assert entries == {} and max(seen, default=0) <= CEILING


def test_one_run_redacts_a_bounded_total_and_keeps_the_newest(backfill):
    body = "abcdefghij\n" * 450_000  # 4.95 MB each
    entries, seen = backfill(*[body] * 6)
    assert sum(seen) <= 2 * CEILING + 1000
    assert sorted(entries) == [4, 5]


def test_an_ordinary_run_archives_every_output(backfill):
    entries, _ = backfill(*[f"{i} ordinary output\n" * 2_000 for i in range(20)])
    assert sorted(entries) == list(range(20))


def test_nothing_is_counted_for_text_that_was_not_kept(backfill):
    entries, _ = backfill("abcdefghij\n" * 800_000)
    e = entries[0]
    assert e["chars"] == len(e["response"]) < CAP + 100
    assert e["tokens_est"] == int(len(e["response"]) / measure.CHARS_PER_TOKEN)


def test_a_result_blank_after_redaction_is_not_archived(backfill, monkeypatch):
    monkeypatch.setattr(cp, "redact_credentials", lambda text, **kw: " \n")
    assert backfill("ordinary output\n" * 400)[0] == {}
