"""Token Optimizer's own notes cost what the requests that carried them were billed."""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/token-optimizer/scripts"))
from test_savings_evidence_labels import m  # noqa: F401
from test_session_effect import END, START, _counted, _db, _inject, _line, _session, _write

DEAR, CHEAP = "claude-fable-5-2", "claude-haiku-4-5"
NOTE = "[Token Optimizer] " + "n" * 4000


def _ask(ident, model=DEAR, written=0, read=0, hour=True, fresh=10):
    return _line({"type": "assistant", "requestId": ident, "timestamp": "2026-10-05T10:00:00Z", "message": {
        "id": "m" + ident, "model": model, "content": [], "usage": {
            "input_tokens": fresh, "cache_creation_input_tokens": written, "cache_read_input_tokens": read,
            "cache_creation": {"ephemeral_1h_input_tokens": written if hour else 0,
                               "ephemeral_5m_input_tokens": 0 if hour else written}}}})


def _cost(m, tmp_path, lines, cheap_lines=()):
    """Notes sit in one session; every saving, so every average rate, comes from another."""
    from _measure import session_effect
    (tmp_path / "effect").mkdir()  # the module fixture keeps its own store in tmp_path
    db = _db(tmp_path / "effect")
    _session(db, "dear", _write(tmp_path / "dear.jsonl", lines), 1000, 1000)
    _session(db, "cheap", _write(tmp_path / "cheap.jsonl", [_ask("c", CHEAP), *cheap_lines]), 1000, 1000)
    _counted(db, "cheap", 1_000_000, 1_000_000, usd=1.1)  # half a dollar per million, both kinds
    out = session_effect.compute(db, START, END, scan_budget_s=None, facade=m)["overhead"]
    again = session_effect.compute(db, START, END, scan_budget_s=None, facade=m)["overhead"]
    assert again == out  # the stored scan prices the same
    return out


def test_notes_are_priced_on_their_own_session_not_on_the_average(m, tmp_path):
    from _measure import session_effect
    size = session_effect._tokens(NOTE)
    out = _cost(m, tmp_path, [_inject(NOTE), _ask("a", written=50000), _ask("b", written=100, read=50000),
                              _ask("c", written=100, read=50100)])
    # Fable 5.2: 16 to write for an hour, 0.2 to read.
    assert (out["injected_tokens"], out["reread_tokens"]) == (size, 2 * size)
    assert out["usd"] == pytest.approx(size * (16 + .2 + .2) / 1e6, abs=1e-6)
    assert out["unpriced_tokens"] == 0


@pytest.mark.parametrize("second,rate", [
    (dict(written=60000), 16), (dict(written=60000, hour=False), 10), (dict(written=100, read=50000), .2)])
def test_a_rebuilt_cache_pays_the_write_again(m, tmp_path, second, rate):
    from _measure import session_effect
    size = session_effect._tokens(NOTE)
    out = _cost(m, tmp_path, [_inject(NOTE), _ask("a", written=50000, hour=False), _ask("b", **second)])
    assert out["usd"] == pytest.approx(size * (10 + rate) / 1e6, abs=1e-6)


def test_each_session_uses_its_own_model_and_a_compaction_ends_the_cost(m, tmp_path):
    from _measure import session_effect
    size = session_effect._tokens(NOTE)
    boundary = _line({"type": "system", "subtype": "compact_boundary", "timestamp": "2026-10-05T10:00:00Z"})
    out = _cost(m, tmp_path, [_inject(NOTE), _ask("a", written=50000), boundary, _inject(NOTE),
                              _ask("b", written=9000)],
                [_inject(NOTE), _ask("d", CHEAP, written=50000, hour=False)])
    assert out["usd"] == pytest.approx(size * (16 + 16 + 1.25) / 1e6, abs=1e-6)


def test_only_a_request_without_a_price_card_uses_the_average(m, tmp_path):
    from _measure import session_effect
    size = session_effect._tokens(NOTE)
    out = _cost(m, tmp_path, [_inject(NOTE), _ask("a", "no-such-model", written=50000),
                              _ask("b", written=100, read=50000)])
    assert out["usd"] == pytest.approx(size * (.55 + .2) / 1e6, abs=1e-6)


def test_a_fetch_back_call_is_split_out_at_the_same_prices(m, tmp_path):
    from _measure import session_effect
    command = "python3 /plugin/scripts/measure.py expand abcdef0123456789"
    call = json.loads(_ask("a", written=50000))
    call["message"]["content"] = [{"type": "tool_use", "id": "u", "name": "Bash", "input": {"command": command}}]
    out = _cost(m, tmp_path, [_line(call), _ask("b", written=900, read=50000), _ask("c", written=100, read=50900)])
    expected = session_effect._tokens(command) * (16 + .2) / 1e6
    assert out["expand_usd"] == out["usd"] == pytest.approx(expected, abs=1e-6)


def test_a_long_prompt_uses_the_long_card(m, tmp_path):
    from _measure import own_note_price, session_effect
    assert own_note_price.LONG_PROMPT == m.ANTHROPIC_LONG_CONTEXT_INPUT_THRESHOLD
    size = session_effect._tokens(NOTE)
    out = _cost(m, tmp_path, [_inject(NOTE), _ask("a", "claude-haiku-5-5", written=150000),
                              _ask("b", "claude-haiku-5-5", written=100, read=90000)])
    # 0.5 card above 100,000 tokens (1 to write for an hour); the second prompt is shorter but read less than
    # the note's place in the context, so it rebuilt nothing it could prove and pays a read on the small card.
    assert out["usd"] == pytest.approx(size * (1 + .01) / 1e6, abs=1e-6)
