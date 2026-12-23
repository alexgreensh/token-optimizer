"""With no window set, the context figure counts against Claude Code's own 400K (#396)."""
import json

import pytest

from test_status_bar_compact_window import SID, _write_settings, _write_transcript, sb  # noqa: F401 - sb is a fixture
from test_statusline_compact_window import _payload, _run

OPUS = "claude-opus-5-6"


def _row(version="2.1.355", model=OPUS):
    row = {"type": "assistant", "timestamp": "2026-12-23T09:00:00Z",
           "message": {"model": model, "usage": {"input_tokens": 5, "cache_read_input_tokens": 319_995}}}
    return json.dumps(dict(row, version=version) if version else row)


def _pct(out):
    return int(out.split("%")[0].split()[-1])


CASES = [
    # settings, env, version, model, window the figure counts against
    ({}, {}, "2.1.355", OPUS, 400_000),
    ({"modelSettings": {OPUS: {"autoCompactWindow": "auto"}}}, {}, "2.1.355", OPUS, 400_000),
    ({"autoCompactWindow": "auto"}, {}, "2.1.334", OPUS, 400_000),
    ({}, {}, "2.1.355", "claude-haiku-5-5-20261001", 400_000),
    ({}, {"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "400k"}, "2.1.355", OPUS, 400_000),
    # Claude Code's own number stands:
    ({}, {}, "2.1.333", OPUS, None),
    ({}, {}, None, OPUS, None),
    ({}, {}, "2.1.355", "claude-opus-4-6[1m]", None),
    ({}, {}, "2.1.355", "some-gateway-alias", None),
    ({"autoCompactEnabled": False}, {}, "2.1.355", OPUS, None),
    ({}, {"DISABLE_AUTO_COMPACT": "1"}, "2.1.355", OPUS, None),
    ({"modelSettings": {OPUS: {"autoCompactWindow": 1_000_000}}}, {}, "2.1.355", OPUS, None),
]


@pytest.mark.parametrize("settings,env,version,model,window", CASES)
def test_the_status_command_names_the_default_window(sb, monkeypatch, settings, env, version, model, window):  # noqa: F811
    for name in ("DISABLE_AUTO_COMPACT", "DISABLE_COMPACT", "AI_AGENT"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    _write_transcript(sb, [_row(version, model)])
    _write_settings(sb, settings)
    got = sb.status_bar_payload(SID)["compactWindow"]
    shown = got["tokens"] or got["tuned"]
    assert (shown if shown and shown < 1_000_000 else None) == window


@pytest.mark.parametrize("settings,env,version,model,window", CASES)
def test_the_status_line_counts_against_it(tmp_path, monkeypatch, settings, env, version, model, window):
    for name in ("DISABLE_AUTO_COMPACT", "DISABLE_COMPACT"):
        monkeypatch.delenv(name, raising=False)
    payload = _payload(tokens=320_000, model=model)
    if version:
        payload["version"] = version
    out, _ = _run(tmp_path, payload, settings=settings, env_extra=env)
    assert _pct(out) == (80 if window else 32)


def test_the_status_line_of_a_session_past_the_default_keeps_the_hosts_number(tmp_path, monkeypatch):
    monkeypatch.delenv("DISABLE_AUTO_COMPACT", raising=False)
    monkeypatch.delenv("DISABLE_COMPACT", raising=False)
    out, _ = _run(tmp_path, _payload(tokens=450_000, model=OPUS, version="2.1.355"), settings={})
    assert _pct(out) == 45


@pytest.mark.parametrize("settings", [{}, {"autoCompactWindow": 400_000}])
def test_the_quality_score_gets_the_share_of_the_model_window(tmp_path, monkeypatch, settings):
    """Tokens without a percentage: the line shows 80%, the score's file says 32%."""
    monkeypatch.delenv("DISABLE_AUTO_COMPACT", raising=False)
    monkeypatch.delenv("DISABLE_COMPACT", raising=False)
    payload = _payload(tokens=320_000, model=OPUS, version="2.1.355")
    del payload["context_window"]["used_percentage"], payload["context_window"]["remaining_percentage"]
    out, cache = _run(tmp_path, payload, settings=settings)
    assert _pct(out) == 80
    assert json.loads((cache / "live-fill.json").read_text())["used_percentage"] == 32


def test_a_suffix_counts_since_2_1_304(sb):  # noqa: F811
    for agent, tokens in (("claude-code_2-1-303_agent", 100_000), ("claude-code_2-1-304_agent", 400_000), ("", 400_000)):
        env = {"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "400k", "AI_AGENT": agent}
        assert sb.effective_compact_window(OPUS, env=env, settings={})[0] == tokens


def test_the_4_6_models_and_a_percentage_count_from_the_full_window(sb):  # noqa: F811
    assert sb.effective_compact_window("claude-opus-4-6[1m]", env={}, settings={})[0] == 967_000
    assert sb.effective_compact_window(OPUS, env={"CLAUDE_AUTOCOMPACT_PCT_OVERRIDE": "50"}, settings={})[0] == 483_500


def test_the_default_changes_the_display_only(sb, monkeypatch):  # noqa: F811
    """Score, nudges and checkpoints keep reading the share of the model window."""
    monkeypatch.setattr(sb, "_read_settings_json", lambda: ({}, None))
    monkeypatch.setattr(sb, "_resolve_feature_env", lambda name: None)
    got = sb.compute_quality_score({
        "messages": [("user", "hello", 40, None)], "tool_results": [], "system_reminders": [], "reads": [], "writes": [],
        "compactions": 0, "agent_dispatches": [], "decisions": [], "context_tokens": 320_000,
        "model_context_window": 1_000_000, "model": OPUS, "tool_calls": 0}, session_id="s1")
    assert got["breakdown"]["context_fill_degradation"]["fill_pct"] == 32.0
    assert got["fill_warning"] is None
