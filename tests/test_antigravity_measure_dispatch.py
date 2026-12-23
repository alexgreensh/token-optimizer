"""U8 — Antigravity collector, summary, and dispatch in measure.py.

Google Antigravity sessions are collected into the same trends.db the other
adapters use, but they are consent-gated, priced honestly, keyed per-surface,
and flagged ``platform=antigravity`` so the credits/estimated tiers never mix
them with Claude/Copilot/Hermes data. These tests drive the collector directly
(with ``runtime_env.antigravity_home`` and ``antigravity_state.read_all_sessions``
patched) so the trends DB, restore-context, and pricing paths are exercised
without any real ~/.gemini data.

Run: python3 -m pytest tests/test_antigravity_measure_dispatch.py -v
"""
from __future__ import annotations

import importlib
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "skills" / "token-optimizer" / "scripts"


def _scripts_modules():
    return [
        name for name, mod in list(sys.modules.items())
        if getattr(mod, "__file__", None)
        and str(SCRIPTS) in str(Path(mod.__file__).resolve().parent)
    ]


def _purge_scripts_modules():
    for name in _scripts_modules():
        del sys.modules[name]


@pytest.fixture(autouse=True)
def _cleanup_modules():
    snapshot = {name: sys.modules[name] for name in _scripts_modules()}
    yield
    _purge_scripts_modules()
    sys.modules.update(snapshot)


def _import_measure(monkeypatch, tmp_path):
    snap = tmp_path / "snap"
    snap.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("TOKEN_OPTIMIZER_SNAPSHOT_DIR", str(snap))
    monkeypatch.setenv("TOKEN_OPTIMIZER_RUNTIME", "antigravity")
    monkeypatch.setenv("TOKEN_OPTIMIZER_NO_PROC_SCAN", "1")
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    _purge_scripts_modules()
    mod = importlib.import_module("measure")
    return mod, snap


def _patch_homes(monkeypatch, mod, tmp_path):
    """Point antigravity_home at a temp dir (under the strict safe-home it is
    normally rejected, so we patch runtime_env directly at call time)."""
    gemini = tmp_path / "gemini"
    gemini.mkdir(parents=True, exist_ok=True)
    import runtime_env  # noqa: PLC0415

    monkeypatch.setattr(runtime_env, "antigravity_home", lambda: gemini)
    return gemini


def _grant_consent(gemini):
    dd = gemini / "token-optimizer"
    dd.mkdir(parents=True, exist_ok=True)
    (dd / "config.json").write_text(json.dumps({"antigravity_consent": True}), encoding="utf-8")


def _patch_sessions(monkeypatch, sessions):
    import antigravity_state  # noqa: PLC0415

    monkeypatch.setattr(antigravity_state, "read_all_sessions", lambda *a, **k: list(sessions))


def _session(conv_id="abc123", surface="antigravity", *, model="gemini-3.5-flash",
             fresh=1000, output=500, cache_read=2000, credits=0, killed=False,
             not_fully_idle=False, title="Fix the parser", workspace="/home/u/proj",
             start=None):
    start = start if start is not None else max(time.time(), time.time() // 86400 * 86400 + 900) - 600  # stay on one UTC day
    return {
        "conversation_id": conv_id,
        "surface": surface,
        "title": title,
        "workspace": workspace,
        "killed": killed,
        "not_fully_idle": not_fully_idle,
        "input_tokens": fresh,
        "output_tokens": output,
        "cache_read_tokens": cache_read,
        "thinking_tokens": 50,
        "user_input_count": 3,
        "tool_call_count": 2,
        "generations": [{"output_tokens": output}],
        "model_display_name": model,
        "last_max_context": 1000000,
        "credit_cost": credits,
        "consumed_credits": credits,
        "start_time": start,
        "end_time": start + 500,
    }


def _rows(mod, snap):
    db = snap / "trends.db"
    if not db.exists():
        return []
    conn = sqlite3.connect(db)
    try:
        try:
            return conn.execute(
                "SELECT jsonl_path, platform, cost_source, cost_usd, credits, incomplete, "
                "input_tokens, output_tokens FROM session_log ORDER BY id"
            ).fetchall()
        except sqlite3.OperationalError:
            return []
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# consent gate
# ---------------------------------------------------------------------------

def test_no_consent_collects_zero_rows(monkeypatch, tmp_path):
    mod, snap = _import_measure(monkeypatch, tmp_path)
    _patch_homes(monkeypatch, mod, tmp_path)  # no consent file written
    _patch_sessions(monkeypatch, [_session()])
    assert mod._collect_antigravity_sessions(days=90, quiet=True) == 0
    assert _rows(mod, snap) == []


# ---------------------------------------------------------------------------
# rollup: platform identity + list-price estimation (R8)
# ---------------------------------------------------------------------------

def test_rollup_inserts_platform_antigravity_with_list_price(monkeypatch, tmp_path):
    mod, snap = _import_measure(monkeypatch, tmp_path)
    gemini = _patch_homes(monkeypatch, mod, tmp_path)
    _grant_consent(gemini)
    _patch_sessions(monkeypatch, [_session()])
    n = mod._collect_antigravity_sessions(days=90, quiet=True)
    assert n == 1
    rows = _rows(mod, snap)
    assert len(rows) == 1
    (jsonl_path, platform, cost_source, cost_usd, credits, incomplete, imp, outp) = rows[0]
    assert jsonl_path == "antigravity:antigravity:abc123"
    assert platform == "antigravity"
    assert cost_source == "antigravity_list_price_estimate"
    assert credits is None
    assert incomplete == 0
    assert imp == 1000 + 2000  # Gemini input is fresh + cache-read
    assert outp == 500
    # The collector priced this session at Gemini list rates (input/cache/output).
    expected = mod._get_model_cost("gemini-3.5-flash", 1000, 500, cache_read=2000)
    assert cost_usd == pytest.approx(expected, abs=1e-9)


def test_rollup_credits_path_prices_zero_usd(monkeypatch, tmp_path):
    """Antigravity credits are Antigravity's own figure, never a USD estimate."""
    mod, snap = _import_measure(monkeypatch, tmp_path)
    gemini = _patch_homes(monkeypatch, mod, tmp_path)
    _grant_consent(gemini)
    _patch_sessions(monkeypatch, [_session(credits=128)])
    mod._collect_antigravity_sessions(days=90, quiet=True)
    (_jp, _plt, cost_source, cost_usd, credits, _inc, _imp, _out) = _rows(mod, snap)[0]
    assert cost_source == "antigravity_credits"
    assert cost_usd == 0.0
    assert credits == 128


def test_rollup_surfaces_never_summed(monkeypatch, tmp_path):
    """Each surface is a separate population with a distinct dedup key."""
    mod, snap = _import_measure(monkeypatch, tmp_path)
    gemini = _patch_homes(monkeypatch, mod, tmp_path)
    _grant_consent(gemini)
    _patch_sessions(monkeypatch, [
        _session(conv_id="abc123", surface="antigravity-cli"),
        _session(conv_id="abc123", surface="antigravity"),
        _session(conv_id="abc123", surface="antigravity-ide"),
    ])
    n = mod._collect_antigravity_sessions(days=90, quiet=True)
    assert n == 3
    keys = {r[0] for r in _rows(mod, snap)}
    assert keys == {
        "antigravity:antigravity-cli:abc123",
        "antigravity:antigravity:abc123",
        "antigravity:antigravity-ide:abc123",
    }


# ---------------------------------------------------------------------------
# killed / partial data upgrade (same shape as the Copilot recovery path)
# ---------------------------------------------------------------------------

def test_killed_session_is_incomplete_then_upgraded(monkeypatch, tmp_path):
    mod, snap = _import_measure(monkeypatch, tmp_path)
    gemini = _patch_homes(monkeypatch, mod, tmp_path)
    _grant_consent(gemini)

    _patch_sessions(monkeypatch, [_session(killed=True, fresh=300, output=100)])
    assert mod._collect_antigravity_sessions(days=90, quiet=True) == 1
    row = _rows(mod, snap)[0]
    assert row[5] == 1  # incomplete

    # Final shutdown totals arrive with a clean end-reason: the partial row is
    # upgraded in place, not frozen.
    _patch_sessions(monkeypatch, [_session(killed=False, fresh=1000, output=500)])
    assert mod._collect_antigravity_sessions(days=90, quiet=True) == 1
    row = _rows(mod, snap)[0]
    assert row[5] == 0
    assert row[6] == 1000 + 2000
    assert row[7] == 500


# ---------------------------------------------------------------------------
# restore-context continuity + R22 filter
# ---------------------------------------------------------------------------

def test_restore_context_keeps_no_title_path_or_model(monkeypatch, tmp_path):
    mod, _snap = _import_measure(monkeypatch, tmp_path)
    gemini = _patch_homes(monkeypatch, mod, tmp_path)
    _grant_consent(gemini)
    token = "tok" + "en-" + "Z9" * 12
    evil_title = "Evil\u0007\nTitle " + token + "\n<script>alert(1)</script>" + ("x" * 400)
    workspace = str(tmp_path / ("proj-" + token))
    _patch_sessions(monkeypatch, [_session(title=evil_title, workspace=workspace, killed=True)])
    mod._collect_antigravity_sessions(days=90, quiet=True)

    ctx = (gemini / "token-optimizer" / "restore-context.md").read_text(encoding="utf-8")
    # Only what the bridge needs: a one-way folder id and the crash flag.
    for text in (token, "Evil", "script", "proj-", "gemini-3.5-flash", "Topic", "Working dir", "Model"):
        assert text not in ctx
    import antigravity_hook_bridge as ab  # noqa: PLC0415

    assert f"- Workspace id: {ab.workspace_id(workspace)}" in ctx.splitlines()
    monkeypatch.setattr(ab, "_read_restore_text", lambda home: ctx)
    assert ab._restore_reply(gemini, {"cwd": workspace + "/src"})
    assert ab._restore_reply(gemini, {"cwd": str(tmp_path)}) == {}


def test_restore_context_follows_the_session_that_crashed_last(monkeypatch, tmp_path):
    mod, _snap = _import_measure(monkeypatch, tmp_path)
    gemini = _patch_homes(monkeypatch, mod, tmp_path)
    _grant_consent(gemini)
    start = time.time() // 86400 * 86400 + 900
    # An older clean session, then a newer one in the same folder that crashed.
    _patch_sessions(monkeypatch, [_session("aaa111", start=start),
                                  _session("bbb222", start=start + 3000, killed=True)])
    mod._collect_antigravity_sessions(days=90, quiet=True)
    ctx = (gemini / "token-optimizer" / "restore-context.md").read_text(encoding="utf-8")
    assert "clean shutdown" in ctx
    # And the reverse order: the newest session ended cleanly, so no notice.
    _patch_sessions(monkeypatch, [_session("aaa111", start=start, killed=True),
                                  _session("bbb222", start=start + 3000)])
    mod._collect_antigravity_sessions(days=90, quiet=True)
    ctx = (gemini / "token-optimizer" / "restore-context.md").read_text(encoding="utf-8")
    assert "clean shutdown" not in ctx


def test_restore_context_records_killed_note(monkeypatch, tmp_path):
    mod, _snap = _import_measure(monkeypatch, tmp_path)
    gemini = _patch_homes(monkeypatch, mod, tmp_path)
    _grant_consent(gemini)
    _patch_sessions(monkeypatch, [_session(killed=True)])
    mod._collect_antigravity_sessions(days=90, quiet=True)
    ctx = (gemini / "token-optimizer" / "restore-context.md").read_text(encoding="utf-8")
    assert "clean shutdown" in ctx


def test_no_consent_writes_no_restore_context(monkeypatch, tmp_path):
    mod, _snap = _import_measure(monkeypatch, tmp_path)
    gemini = _patch_homes(monkeypatch, mod, tmp_path)  # no consent
    _patch_sessions(monkeypatch, [_session()])
    mod._collect_antigravity_sessions(days=90, quiet=True)
    assert not (gemini / "token-optimizer" / "restore-context.md").exists()


# ---------------------------------------------------------------------------
# summary
# ---------------------------------------------------------------------------

def test_summary_per_surface(capsys, monkeypatch, tmp_path):
    mod, _snap = _import_measure(monkeypatch, tmp_path)
    _patch_homes(monkeypatch, mod, tmp_path)
    _patch_sessions(monkeypatch, [
        _session(conv_id="a", surface="antigravity"),
        _session(conv_id="b", surface="antigravity-cli", model="unknown-model"),
    ])
    mod._antigravity_summary()
    out = capsys.readouterr().out
    assert "Google Antigravity summary" in out
    assert "antigravity: 1 session(s)" in out
    assert "antigravity-cli: 1 session(s)" in out
    assert "No Antigravity sessions found yet" not in out


def test_summary_prices_list_price_sessions(capsys, monkeypatch, tmp_path):
    """A list-price session must show a real dollar estimate, not the
    normalizer's placeholder zero (the summary prices, like the collector)."""
    mod, _snap = _import_measure(monkeypatch, tmp_path)
    _patch_homes(monkeypatch, mod, tmp_path)
    _patch_sessions(monkeypatch, [_session(conv_id="a", surface="antigravity")])
    mod._antigravity_summary()
    out = capsys.readouterr().out
    cost_line = next(line for line in out.splitlines() if "Estimated cost" in line)
    assert "Estimated cost: ~$0.00" not in cost_line
    assert "Estimated cost" in cost_line


# ---------------------------------------------------------------------------
# dispatch wiring (read-only smoke: the module must route, not crash)
# ---------------------------------------------------------------------------

def _antigravity_env(tmp_path):
    # Pin HOME + CLAUDE_CONFIG_DIR even for these read-only smokes: the suite-wide
    # host-safety guard requires any file that names install/uninstall verbs to
    # pin both, and it is correct hygiene for a subprocess that cannot touch the
    # developer's real config/launch-agent dirs.
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env.update({
        "HOME": str(home),
        "CLAUDE_CONFIG_DIR": str(home),
        "TOKEN_OPTIMIZER_RUNTIME": "antigravity",
        "TOKEN_OPTIMIZER_SNAPSHOT_DIR": str(tmp_path / "snap"),
        "TOKEN_OPTIMIZER_NO_PROC_SCAN": "1",
    })
    return env


def test_dispatch_antigravity_home_prints_path(tmp_path):
    out = subprocess.run(
        [sys.executable, str(SCRIPTS / "measure.py"), "antigravity-home"],
        capture_output=True, text=True, env=_antigravity_env(tmp_path), timeout=180,
    )
    assert out.returncode == 0
    assert out.stdout.strip().endswith(".gemini")


def test_dispatch_antigravity_summary_exits_zero(tmp_path):
    out = subprocess.run(
        [sys.executable, str(SCRIPTS / "measure.py"), "antigravity-summary"],
        capture_output=True, text=True, env=_antigravity_env(tmp_path), timeout=180,
    )
    assert out.returncode == 0
    assert "Google Antigravity summary" in out.stdout


def test_dispatch_antigravity_doctor_routes_to_doctor(tmp_path):
    out = subprocess.run(
        [sys.executable, str(SCRIPTS / "measure.py"), "antigravity-doctor"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        env=_antigravity_env(tmp_path), timeout=180,
    )
    # The doctor exits 1 when the (fixture) host is not ready; the point of this
    # smoke test is that the dispatch reached antigravity_doctor.main and ran its
    # full check set, not an import/argument crash. So assert on the banner and
    # the summary line, not on a ready exit code. measure.py re-execs its child
    # into UTF-8 mode, so decode the capture as UTF-8 instead of the Windows
    # ANSI codepage (which turned the old em-dash into a replacement glyph).
    assert "Token Optimizer - Google Antigravity doctor" in out.stdout
    assert "checks -" in out.stdout
    assert "Traceback" not in out.stdout + out.stderr
    assert out.returncode in (0, 1)


def test_help_lists_antigravity_commands(tmp_path):
    out = subprocess.run(
        [sys.executable, str(SCRIPTS / "measure.py"), "help"],
        capture_output=True, text=True, env=_antigravity_env(tmp_path), timeout=180,
    )
    for cmd in ("antigravity-doctor", "antigravity-install", "antigravity-uninstall",
                "antigravity-home", "antigravity-rollup", "antigravity-summary"):
        assert cmd in out.stdout


def test_rollup_prices_each_generation_model_and_excludes_unknown(monkeypatch, tmp_path):
    mod, snap = _import_measure(monkeypatch, tmp_path)
    _grant_consent(_patch_homes(monkeypatch, mod, tmp_path))
    raw = _session(fresh=600, output=100, cache_read=110)
    raw['generations'] = [
        {'model_display_name': 'Gemini 3.5 Flash', 'input_tokens': 100, 'output_tokens': 20, 'cache_read_tokens': 10},
        {'model_display_name': 'Gemini 3.6 Flash', 'input_tokens': 200, 'output_tokens': 30, 'cache_read_tokens': 40},
        {'model_display_name': 'Future model', 'input_tokens': 300, 'output_tokens': 50, 'cache_read_tokens': 60},
    ]
    _patch_sessions(monkeypatch, [raw])
    assert mod._collect_antigravity_sessions(days=90, quiet=True) == 1
    row = _rows(mod, snap)[0]
    expected = (mod._get_model_cost('gemini-3.5-flash', 100, 20, cache_read=10)
                + mod._get_model_cost('gemini-3.6-flash', 200, 30, cache_read=40))
    assert row[2] == 'antigravity_list_price_partial'
    assert row[3] == pytest.approx(expected, abs=1e-9)


def test_existing_session_reprices_only_from_available_complete_generations(monkeypatch, tmp_path):
    mod, snap = _import_measure(monkeypatch, tmp_path)
    _grant_consent(_patch_homes(monkeypatch, mod, tmp_path))
    raw = _session(fresh=300, output=50, cache_read=50)
    raw['generations'] = [
        {'model_display_name': 'Gemini 3.5 Flash', 'input_tokens': 100, 'output_tokens': 20, 'cache_read_tokens': 10},
        {'model_display_name': 'Gemini 3.6 Flash', 'input_tokens': 200, 'output_tokens': 30, 'cache_read_tokens': 40},
    ]
    _patch_sessions(monkeypatch, [raw])
    assert mod._collect_antigravity_sessions(days=90, quiet=True) == 1
    db = snap / 'trends.db'
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE session_log SET cost_usd=99, model_usage_breakdown_json='{}' WHERE platform='antigravity'")
    assert mod._collect_antigravity_sessions(days=90, quiet=True) == 1
    expected = (mod._get_model_cost('gemini-3.5-flash', 100, 20, cache_read=10)
                + mod._get_model_cost('gemini-3.6-flash', 200, 30, cache_read=40))
    assert _rows(mod, snap)[0][3] == pytest.approx(expected, abs=1e-9)
    assert mod._collect_antigravity_sessions(days=90, quiet=True) == 0
    truncated = dict(raw, generations=raw['generations'][:1], input_tokens=100, output_tokens=20, cache_read_tokens=10)
    _patch_sessions(monkeypatch, [truncated])
    assert mod._collect_antigravity_sessions(days=90, quiet=True) == 0
    assert _rows(mod, snap)[0][3] == pytest.approx(expected, abs=1e-9)
    _patch_sessions(monkeypatch, [])
    assert mod._collect_antigravity_sessions(days=90, quiet=True) == 0
    assert _rows(mod, snap)[0][3] == pytest.approx(expected, abs=1e-9)


def test_a_session_stored_at_zero_gets_its_price_once(monkeypatch, tmp_path):
    """Gemini 4 sessions were stored without a price. The next collection adds it, if the conversation is still there."""
    mod, snap = _import_measure(monkeypatch, tmp_path)
    _grant_consent(_patch_homes(monkeypatch, mod, tmp_path))
    session_module = mod.antigravity_session

    def conversation(conv_id):
        raw = _session(conv_id, model="Gemini 4 Neon (Medium)", fresh=1000, output=500, cache_read=2000)
        raw["generations"] = [{"model_display_name": "Gemini 4 Neon (Medium)", "input_tokens": 1000,
                               "output_tokens": 500, "cache_read_tokens": 2000}]
        return raw

    kept, gone = conversation("kept"), conversation("gone")
    _patch_sessions(monkeypatch, [kept, gone])
    with monkeypatch.context() as before:  # the version that did not know the model
        before.setattr(session_module, "model_id_for_display_name", lambda name: None)
        assert mod._collect_antigravity_sessions(days=90, quiet=True) == 2
    assert [row[2:4] for row in _rows(mod, snap)] == [("antigravity_no_cost_data", 0.0)] * 2

    _patch_sessions(monkeypatch, [kept])
    # The return value counts changes, not sessions: this row gets its price and its daily figures.
    assert mod._collect_antigravity_sessions(days=90, quiet=True) == 2
    price = mod._get_model_cost("gemini-4-neon", 1000, 500, cache_read=2000)
    stored = {row[0].rsplit(":", 1)[-1]: row[2:4] for row in _rows(mod, snap)}
    assert price > 0 and stored["kept"] == ("antigravity_list_price_estimate", pytest.approx(price, abs=1e-9))
    assert stored["gone"] == ("antigravity_no_cost_data", 0.0)
    assert mod._collect_antigravity_sessions(days=90, quiet=True) == 0
    assert len(_rows(mod, snap)) == 2


def test_cache_read_is_not_duplicated_in_routing_unsplit(monkeypatch, tmp_path):
    mod, snap = _import_measure(monkeypatch, tmp_path)
    _grant_consent(_patch_homes(monkeypatch, mod, tmp_path))
    raw = _session(fresh=100, output=50, cache_read=1000)
    raw['generations'] = [{'model_display_name': 'Gemini 3.5 Flash', 'input_tokens': 100,
                           'output_tokens': 50, 'cache_read_tokens': 1000}]
    _patch_sessions(monkeypatch, [raw])
    assert mod._collect_antigravity_sessions(days=90, quiet=True) == 1
    usage = mod._routing_usage_by_model(days=30)['gemini-3.5-flash']
    assert usage.get('fresh_input', 0) == 100
    assert usage.get('output', 0) == 50
    assert usage.get('cache_read', 0) == 1000
    assert usage.get('unsplit', 0) == 0
