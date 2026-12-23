"""Tests for opt-in MCP deferral (prefix_defer.py) and expected_units_per_session."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
import sys
import time

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "skills" / "token-optimizer" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import measure  # noqa: E402
import prefix_defer  # noqa: E402
from _measure import apply_safe, change_list, cold_guard, keepwarm_auto, prefix_cost, structural_ledger  # noqa: E402

pytestmark = pytest.mark.usefixtures("aged_by_mtime")


def _setup_mac_shaped_profile(tmp_path: Path, monkeypatch, settings_obj: dict, *,
                              sessions: int = 4, reqs_per_session: int = 50,
                              tool_calls: dict | None = None,
                              transcript_rows: list[dict] | None = None,
                              observed_baseline_days: int = 31):
    """Build a Mac-shaped Claude profile with multi-session DB, old settings.json, and project transcript."""
    home = tmp_path / "home"
    claude_dir = home / ".claude"
    project_cwd = tmp_path / "workspace" / "app"
    project_cwd.mkdir(parents=True)
    claude_dir.mkdir(parents=True)
    snap_dir = claude_dir / "data"
    snap_dir.mkdir(parents=True)

    settings_path = claude_dir / "settings.json"
    raw_settings = json.dumps(settings_obj, indent=2) + "\n"
    settings_path.write_bytes(raw_settings.encode("utf-8"))  # text mode writes \r\n on Windows
    old_ts = time.time() - 40 * 86400
    os.utime(settings_path, (old_ts, old_ts))

    # Multi-session trends DB
    today = datetime.now().date().isoformat()
    db_path = snap_dir / "activity.db"
    calls_map = dict(tool_calls or {})
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "CREATE TABLE session_log (session_id TEXT, parent_daily_usage_json TEXT, "
            "daily_calls_json TEXT, last_activity_day TEXT, date TEXT, daily_metrics_json TEXT)"
        )
        conn.execute("CREATE TABLE skill_daily (date TEXT, skill TEXT, invocations INTEGER)")
        if observed_baseline_days > 0:
            baseline_day = (datetime.now() - timedelta(days=observed_baseline_days)).date().isoformat()
            conn.execute(
                "INSERT INTO session_log VALUES (?, ?, ?, ?, ?, ?)",
                (
                    "sess-baseline",
                    json.dumps({baseline_day: {"claude-sonnet-4-20250514": {"requests": 1}}}),
                    json.dumps({baseline_day: 1}),
                    baseline_day,
                    baseline_day,
                    json.dumps({baseline_day: {"tool_calls": {}}}),
                ),
            )
        for idx in range(sessions):
            usage = {
                today: {
                    "claude-sonnet-4-20250514": {
                        "fresh_input": 500,
                        "output": 2000,
                        "cache_read": 500_000,
                        "cache_create_1h": 20_000,
                        "cache_create": 20_000,
                        "requests": reqs_per_session,
                    }
                }
            }
            conn.execute(
                "INSERT INTO session_log VALUES (?, ?, ?, ?, ?, ?)",
                (
                    f"sess-{idx}",
                    json.dumps(usage),
                    json.dumps({today: reqs_per_session}),
                    today,
                    today,
                    json.dumps({today: {"tool_calls": calls_map}}),
                ),
            )

    # Project transcript
    proj_dir = claude_dir / "projects" / measure._encode_project_dir_name(str(project_cwd.resolve()))
    proj_dir.mkdir(parents=True)
    stamp = datetime.now(timezone.utc).isoformat()
    rows = transcript_rows if transcript_rows is not None else [
        {
            "timestamp": stamp,
            "cwd": str(project_cwd.resolve()),
            "tools": [
                {
                    "name": "mcp__giant_unused__export_all",
                    "description": "Large eager MCP tool schema carrying thousands of chars per turn. " * 25,
                    "input_schema": {"type": "object", "properties": {"scope": {"type": "string"}}},
                },
                {
                    "name": "mcp__giant_unused__sync_records",
                    "description": "Second large eager MCP tool schema on the same unused server. " * 25,
                    "input_schema": {"type": "object", "properties": {"batch": {"type": "integer"}}},
                },
            ],
        }
    ]
    transcript = proj_dir / "session-1.jsonl"
    transcript.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    monkeypatch.chdir(project_cwd)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    for key in ("ANTHROPIC_BASE_URL", "ENABLE_TOOL_SEARCH",
                "CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS", "CLAUDE_CODE_DISABLE_MCP_DEFERRED"):
        monkeypatch.delenv(key, raising=False)

    monkeypatch.setattr(measure, "HOME", home)
    monkeypatch.setattr(measure, "CLAUDE_DIR", claude_dir)
    monkeypatch.setattr(measure, "SETTINGS_PATH", settings_path)
    monkeypatch.setattr(measure, "SNAPSHOT_DIR", snap_dir)
    monkeypatch.setattr(measure, "detect_runtime", lambda: "claude")
    monkeypatch.setattr(measure, "_is_foreign_runtime", lambda: False)
    monkeypatch.setattr(measure, "_open_trends_db_readonly", lambda **kw: sqlite3.connect(db_path))
    monkeypatch.setattr(measure, "_use_codex_session_adapter", lambda: False)
    monkeypatch.setattr(
        measure,
        "_parse_session_jsonl",
        lambda p: {"daily_metrics": {today: {"skills": {}, "tool_calls": calls_map}}},
    )
    monkeypatch.setattr(measure, "measure_components", lambda: {"mcp_tools": measure.count_mcp_tools_and_servers()})
    monkeypatch.setattr(
        measure,
        "_collect_management_data",
        lambda **kw: {"mcp_servers": {"active": [{"name": n, "source": "local"} for n in (settings_obj.get("mcpServers") or {})]}},
    )
    monkeypatch.setattr(apply_safe.autocompact_advice, "recommend", lambda f: None)
    monkeypatch.setattr(cold_guard, "plan_item", lambda f: None)
    monkeypatch.setattr(keepwarm_auto, "plan_item", lambda f: None)

    return home, claude_dir, settings_path, raw_settings.encode("utf-8")


def test_defer_mcp_alwaysload_apply_and_undo_roundtrip(tmp_path, monkeypatch, capsys):
    """Unused alwaysLoad=true MCP server gets defer_mcp item with expected_units_per_session, applies & undoes cleanly."""
    settings = {
        "unrelatedSetting": 42,
        "mcpServers": {
            "giant_unused": {"command": "node", "args": ["giant.js"], "alwaysLoad": True},
        },
    }
    _, _, settings_path, orig_bytes = _setup_mac_shaped_profile(tmp_path, monkeypatch, settings, sessions=4, reqs_per_session=50)

    # Preview via CLI --json NEVER writes settings.json
    assert apply_safe.main(measure, ["--json"]) == 0
    preview = json.loads(capsys.readouterr().out)
    assert settings_path.read_bytes() == orig_bytes
    # No secrets or hashes leaked into display JSON
    assert "giant.js" not in json.dumps(preview)
    assert "sha256" not in json.dumps(preview)

    items = [i for i in preview["items"] if i["id"] == "defer_mcp:giant_unused"]
    assert len(items) == 1
    item = items[0]
    assert item["kind"] == "defer_mcp"
    assert item["tokens_per_request"] > 500
    assert item["expected_units_per_session"] is not None
    assert item["expected_units_per_session"] > 0

    # Independent arithmetic oracle for expected_units_per_session:
    # 4 sessions, 50 reqs/session, 1 session-start write per session (cache_read=500k > cw=20k so cold=0).
    # Sonnet 4: cache_read = 0.1x input, cache_write_1h = 2.0x input.
    # Units per session = saved_tokens * (50 * 0.1 + 1 * 2.0) = saved_tokens * 7.0
    expected_u = round(item["tokens_per_request"] * 7.0, 2)
    assert item["expected_units_per_session"] == pytest.approx(expected_u, abs=0.05)

    # Approve via CLI --yes --token
    token = preview["token"]
    assert apply_safe.main(measure, ["--yes", "--token", token]) == 0
    applied = json.loads(capsys.readouterr().out)
    assert applied["ok"] is True
    rid = applied["receipt"]["receipt_id"]

    # Postcondition: alwaysLoad removed, server still enabled & callable, unrelated setting preserved!
    after = json.loads(settings_path.read_text(encoding="utf-8"))
    assert after["unrelatedSetting"] == 42
    assert "giant_unused" in after["mcpServers"]
    assert "alwaysLoad" not in after["mcpServers"]["giant_unused"]
    assert after["mcpServers"]["giant_unused"]["command"] == "node"

    # Structural trim recorded
    trims = structural_ledger.load_trims(measure.SNAPSHOT_DIR)
    assert any(t.get("item") == "giant_unused" and t.get("tokens_after", 0) > 0 for t in trims)

    # Undo restores exact original bytes!
    assert apply_safe.main(measure, ["--undo", rid]) == 0
    undone = json.loads(capsys.readouterr().out)
    assert undone["ok"] is True
    assert settings_path.read_bytes() == orig_bytes


def test_enable_tool_search_apply_and_undo_preserves_env_and_restores_empty_env(tmp_path, monkeypatch):
    """Removing ENABLE_TOOL_SEARCH='false' works with and without sibling env keys and restores exact bytes."""
    for env_dict in ({"ENABLE_TOOL_SEARCH": "false"}, {"ENABLE_TOOL_SEARCH": "false", "KEEP_ME": "yes"}):
        sub = tmp_path / ("only_ets" if len(env_dict) == 1 else "with_sibling")
        settings = {
            "env": dict(env_dict),
            "mcpServers": {"giant_unused": {"command": "node", "args": ["giant.js"]}},
        }
        _, _, settings_path, orig_bytes = _setup_mac_shaped_profile(sub, monkeypatch, settings, sessions=2, reqs_per_session=20)

        plan = apply_safe.build_plan(measure)
        ets_items = [i for i in plan["items"] if i["id"] == "enable_tool_search"]
        assert len(ets_items) == 1
        ets = ets_items[0]
        assert ets["tokens_per_request"] > 500
        # 20 reqs/session * 0.1 + 1 write/session * 2.0 = 4.0x
        assert ets["expected_units_per_session"] == pytest.approx(round(ets["tokens_per_request"] * 4.0, 2), abs=0.05)

        tok = apply_safe.plan_token([ets])
        res = apply_safe.apply(measure, plan, ["enable_tool_search"], tok)
        assert res["ok"] is True

        saved = json.loads(settings_path.read_text(encoding="utf-8"))
        if len(env_dict) == 1:
            assert "env" not in saved
        else:
            assert saved["env"] == {"KEEP_ME": "yes"}

        undo_res = apply_safe.undo(measure, res["receipt"]["receipt_id"])
        assert undo_res["ok"] is True
        assert settings_path.read_bytes() == orig_bytes


def test_known_bad_controls_block_unsafe_deferral_and_tampered_undo(tmp_path, monkeypatch):
    """Used servers, proxy URLs, beta/defer disable flags, env overrides, stale tokens, and later edits all block safely."""
    base_settings = {
        "env": {"ENABLE_TOOL_SEARCH": "false"},
        "mcpServers": {"giant_unused": {"command": "node", "alwaysLoad": True}},
    }

    # 1. Server with 1 call in 30d -> NEVER proposed
    _setup_mac_shaped_profile(
        tmp_path / "used",
        monkeypatch,
        {"mcpServers": {"giant_unused": {"command": "node", "alwaysLoad": True}}},
        tool_calls={"mcp__giant_unused__export_all": 1},
    )
    plan_used = apply_safe.build_plan(measure)
    assert not any(i["kind"] in ("defer_mcp", "enable_tool_search") for i in plan_used["items"])

    # 2. Custom ANTHROPIC_BASE_URL proxy -> blocks both defer_mcp and enable_tool_search
    _setup_mac_shaped_profile(tmp_path / "proxy", monkeypatch, base_settings)
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://proxy.corp.example")
    plan_proxy = apply_safe.build_plan(measure)
    assert not any(i["kind"] in ("defer_mcp", "enable_tool_search") for i in plan_proxy["items"])

    # 3. CLAUDE_CODE_DISABLE_MCP_DEFERRED=1 -> blocks both
    _setup_mac_shaped_profile(tmp_path / "disabled", monkeypatch, base_settings)
    monkeypatch.setenv("CLAUDE_CODE_DISABLE_MCP_DEFERRED", "1")
    plan_dis = apply_safe.build_plan(measure)
    assert not any(i["kind"] in ("defer_mcp", "enable_tool_search") for i in plan_dis["items"])

    # 4. Process env ENABLE_TOOL_SEARCH=false overrides settings.json -> blocks enable_tool_search
    _setup_mac_shaped_profile(tmp_path / "env_ovr", monkeypatch, {
        "env": {"ENABLE_TOOL_SEARCH": "false"},
        "mcpServers": {"giant_unused": {"command": "node"}},
    })
    monkeypatch.setenv("ENABLE_TOOL_SEARCH", "false")
    plan_env = apply_safe.build_plan(measure)
    assert not any(i["kind"] == "enable_tool_search" for i in plan_env["items"])

    # 5. Stale token after settings change -> apply refuses and writes nothing
    _, _, spath, _ = _setup_mac_shaped_profile(
        tmp_path / "stale",
        monkeypatch,
        {"mcpServers": {"giant_unused": {"command": "node", "alwaysLoad": True}}},
    )
    plan = apply_safe.build_plan(measure)
    defer_item = next(i for i in plan["items"] if i["id"] == "defer_mcp:giant_unused")
    tok = apply_safe.plan_token([defer_item])
    tampered = json.dumps({"mcpServers": {"giant_unused": {"command": "python3", "alwaysLoad": True}}}) + "\n"
    spath.write_text(tampered, encoding="utf-8")
    assert apply_safe.apply(measure, plan, ["defer_mcp:giant_unused"], tok)["ok"] is False
    assert spath.read_text(encoding="utf-8") == tampered

    # 6. Undo refuses to overwrite an independent later user edit (both defer_mcp and enable_tool_search)
    _, _, spath2, _ = _setup_mac_shaped_profile(
        tmp_path / "later_edit",
        monkeypatch,
        {"mcpServers": {"giant_unused": {"command": "node", "alwaysLoad": True}}},
    )
    plan2 = apply_safe.build_plan(measure)
    defer2 = next(i for i in plan2["items"] if i["id"] == "defer_mcp:giant_unused")
    res2 = apply_safe.apply(measure, plan2, ["defer_mcp:giant_unused"], apply_safe.plan_token([defer2]))
    assert res2["ok"] is True
    # User independently edits command after apply
    edited = json.loads(spath2.read_text(encoding="utf-8"))
    edited["mcpServers"]["giant_unused"]["command"] = "deno"
    spath2.write_text(json.dumps(edited, indent=2) + "\n", encoding="utf-8")
    undo_res = apply_safe.undo(measure, res2["receipt"]["receipt_id"])
    assert undo_res["ok"] is False
    assert json.loads(spath2.read_text(encoding="utf-8"))["mcpServers"]["giant_unused"]["command"] == "deno"

    # 7. Undo for enable_tool_search refuses if user later set ENABLE_TOOL_SEARCH="auto"
    _, _, spath3, _ = _setup_mac_shaped_profile(
        tmp_path / "later_ets",
        monkeypatch,
        {"env": {"ENABLE_TOOL_SEARCH": "false"}, "mcpServers": {"giant_unused": {"command": "node"}}},
    )
    plan3 = apply_safe.build_plan(measure)
    ets3 = next(i for i in plan3["items"] if i["id"] == "enable_tool_search")
    res3 = apply_safe.apply(measure, plan3, ["enable_tool_search"], apply_safe.plan_token([ets3]))
    assert res3["ok"] is True
    edited3 = json.loads(spath3.read_text(encoding="utf-8"))
    edited3["env"] = {"ENABLE_TOOL_SEARCH": "auto"}
    spath3.write_text(json.dumps(edited3, indent=2) + "\n", encoding="utf-8")
    undo_res3 = apply_safe.undo(measure, res3["receipt"]["receipt_id"])
    assert undo_res3["ok"] is False
    assert json.loads(spath3.read_text(encoding="utf-8"))["env"]["ENABLE_TOOL_SEARCH"] == "auto"

    # 8. Foreign runtime cannot apply
    _, _, spath4, orig4 = _setup_mac_shaped_profile(
        tmp_path / "foreign",
        monkeypatch,
        {"mcpServers": {"giant_unused": {"command": "node", "alwaysLoad": True}}},
    )
    plan4 = apply_safe.build_plan(measure)
    defer4 = next(i for i in plan4["items"] if i["id"] == "defer_mcp:giant_unused")
    tok4 = apply_safe.plan_token([defer4])
    monkeypatch.setattr(measure, "_is_foreign_runtime", lambda: True)
    assert apply_safe.apply(measure, plan4, ["defer_mcp:giant_unused"], tok4)["ok"] is False
    assert spath4.read_bytes() == orig4


def test_crash_after_defer_write_before_item_receipt_recovers_on_undo(tmp_path, monkeypatch):
    """If process crashes right after settings write before item receipt, undo still restores original bytes."""
    settings = {"mcpServers": {"giant_unused": {"command": "node", "alwaysLoad": True}}}
    _, _, settings_path, orig_bytes = _setup_mac_shaped_profile(tmp_path, monkeypatch, settings)
    plan = apply_safe.build_plan(measure)
    defer_item = next(i for i in plan["items"] if i["id"] == "defer_mcp:giant_unused")
    tok = apply_safe.plan_token([defer_item])

    real_append = apply_safe._append_receipt

    def crash_on_item(facade, rec):
        if rec.get("status") == "item":
            raise RuntimeError("simulated hard crash after settings write")
        return real_append(facade, rec)

    monkeypatch.setattr(apply_safe, "_append_receipt", crash_on_item)
    with pytest.raises(RuntimeError):
        apply_safe._apply_locked(measure, ["defer_mcp:giant_unused"], tok)

    # Write landed on disk
    assert "alwaysLoad" not in json.loads(settings_path.read_text(encoding="utf-8"))["mcpServers"]["giant_unused"]

    monkeypatch.setattr(apply_safe, "_append_receipt", real_append)
    pending = next(r for r in apply_safe._receipts(measure) if r.get("status") == "pending")
    undo_res = apply_safe.undo(measure, pending["receipt_id"])
    assert undo_res["ok"] is True
    assert settings_path.read_bytes() == orig_bytes


def test_prefix_cost_report_units_per_session_and_zero_hotpath_import():
    """prefix_cost_report exposes expected_units_per_session; change_list maps new kinds; hooks stay clean."""
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE session_log (session_id TEXT, parent_daily_usage_json TEXT, daily_calls_json TEXT)")
    today = datetime.now().date().isoformat()
    for sid in ("s1", "s2"):
        usage = {
            today: {
                "claude-sonnet-4-20250514": {
                    "fresh_input": 100,
                    "output": 500,
                    "cache_read": 200_000,
                    "cache_create_1h": 10_000,
                    "cache_create": 10_000,
                    "requests": 40,
                }
            }
        }
        conn.execute("INSERT INTO session_log VALUES (?, ?, ?)", (sid, json.dumps(usage), json.dumps({today: 40})))
    rep = prefix_cost.prefix_cost_report(
        measure, conn, days=30,
        inventory=[{"name": "mcp_giant", "kind": "mcp_server", "tokens": 1000}],
        usage_counts={"mcp_giant": 0},
    )
    assert rep["sessions"] == 2
    row = rep["top_10"][0]
    # 40 reqs/session * 0.1 + 1 write/session * 2.0 = 6.0x -> 6000 units/session
    assert row["expected_units_per_session"] == pytest.approx(6000.0, abs=0.05)

    # Pool overlap mapping in change_list
    assert change_list.KIND_POOL["defer_mcp"] == "mcp"
    assert change_list.KIND_POOL["enable_tool_search"] == "mcp"

    # Zero hot-path latency: prefix_defer must NOT be in _measure mandatory RUNTIME_SOURCES
    from _measure import RUNTIME_SOURCES
    assert "prefix_defer.py" not in RUNTIME_SOURCES


def test_short_observation_window_never_proposes_defer_or_tool_search(tmp_path, monkeypatch):
    """Unknown/observing (<30d) history must never preselect or propose defer_mcp or enable_tool_search."""
    settings = {
        "env": {"ENABLE_TOOL_SEARCH": "false"},
        "mcpServers": {"giant_unused": {"command": "node", "args": ["giant.js"], "alwaysLoad": True}},
    }
    _setup_mac_shaped_profile(tmp_path, monkeypatch, settings, observed_baseline_days=0)
    plan = apply_safe.build_plan(measure)
    assert not any(i["kind"] in ("defer_mcp", "enable_tool_search", "unused_mcp") for i in plan["items"])
