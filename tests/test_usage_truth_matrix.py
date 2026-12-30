"""Synthetic usage-truth ship tests for all Critical and High audit findings.

Every test uses strictly synthetic fixtures inside tmp_path (never real user
transcripts or /private/tmp) and verifies the governing invariant:
  false "unused" is a quality loss; missing, incomplete, or ambiguous evidence
  must resolve to "unknown" or protected, never "0 uses in 30 days".
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "skills" / "token-optimizer" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import measure  # noqa: E402
from _measure import (  # noqa: E402
    apply_safe,
    cleanup_targets,
    dashboard,
    history_rebuild,
    next_actions,
    prefix_cost,
    report_work,
    schema_cost,
    subscription_audits,
    transcript_product,
)

pytestmark = pytest.mark.usefixtures("aged_by_mtime")


def _write_jsonl(path: Path, records: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    return path


def _assistant_tool(ts: str, tool_name: str, tool_input: dict, call_id: str = "tu-1", req_id: str = "req-1") -> dict:
    return {
        "type": "assistant",
        "timestamp": ts,
        "requestId": req_id,
        "message": {
            "id": req_id,
            "model": "claude-sonnet-4-5-20250929",
            "usage": {"input_tokens": 100, "output_tokens": 20, "cache_read_input_tokens": 500},
            "content": [{"type": "tool_use", "id": call_id, "name": tool_name, "input": tool_input}],
        },
    }


def _user_msg(ts: str, content) -> dict:
    return {"type": "user", "timestamp": ts, "message": {"role": "user", "content": content}}


def _clear_caches():
    measure._parse_session_jsonl_cache.clear()
    measure._COMPONENTS_CACHE["data"] = None
    measure._COMPONENTS_CACHE["ts"] = 0


def _setup_claude_home(tmp_path: Path, monkeypatch, skill_names=(), plugin_skills=()):
    tmp_path.mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(tmp_path)
    root = tmp_path / "claude"
    (root / "skills").mkdir(parents=True, exist_ok=True)
    (root / "projects").mkdir(parents=True, exist_ok=True)
    (root / "settings.json").write_text("{}", encoding="utf-8")
    for name in skill_names:
        sdir = root / "skills" / name
        sdir.mkdir(parents=True, exist_ok=True)
        (sdir / "SKILL.md").write_text(f"---\nname: {name}\ndescription: synthetic {name}\n---\nbody\n", encoding="utf-8")
    if plugin_skills:
        plugins_map = {}
        for plug, sname in plugin_skills:
            pdir = root / "plugins" / "cache" / plug
            sdir = pdir / "skills" / sname
            sdir.mkdir(parents=True, exist_ok=True)
            (sdir / "SKILL.md").write_text(f"---\nname: {sname}\ndescription: plugin {sname}\n---\nbody\n", encoding="utf-8")
            plugins_map[f"{plug}@mkt"] = [{"installPath": str(pdir), "scope": "user"}]
        (root / "plugins").mkdir(parents=True, exist_ok=True)
        (root / "plugins" / "installed_plugins.json").write_text(
            json.dumps({"plugins": plugins_map}), encoding="utf-8"
        )
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(root))
    monkeypatch.setattr(measure, "CLAUDE_DIR", root)
    monkeypatch.setattr(measure, "HOME", tmp_path)
    monkeypatch.setattr(measure, "SETTINGS_PATH", root / "settings.json")
    monkeypatch.setattr(measure, "SNAPSHOT_DIR", root / "snap")
    monkeypatch.setattr(measure, "TRENDS_DB", root / "snap" / "trends.db")
    monkeypatch.setattr(measure, "detect_runtime", lambda: "claude")
    monkeypatch.setattr(measure, "_is_foreign_runtime", lambda: False)
    monkeypatch.setattr(measure, "_use_codex_session_adapter", lambda *a, **kw: False)
    _clear_caches()
    return root


def _seed_apply_safe_env(tmp_path: Path, monkeypatch, days_ago_list: list[int],
                         skill_names=("alpha", "beta", "gamma"), used_skills=(),
                         parsed_override=None):
    root = _setup_claude_home(tmp_path, monkeypatch, skill_names=skill_names)
    old_ts = time.time() - 45 * 86400
    for name in skill_names:
        os.utime(root / "skills" / name, (old_ts, old_ts))
    os.utime(root / "settings.json", (old_ts, old_ts))
    db = root / "trends.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE session_log (jsonl_path TEXT, parent_daily_usage_json TEXT, "
        "daily_calls_json TEXT, last_activity_day TEXT, first_activity_day TEXT, "
        "date TEXT, daily_metrics_json TEXT, incomplete INTEGER DEFAULT 0)"
    )
    conn.execute("CREATE TABLE skill_daily (date TEXT, skill TEXT, invocations INTEGER)")
    now = datetime.now().astimezone()  # session_log keeps local days
    sessions = []
    for idx, d_ago in enumerate(days_ago_list):
        dt = now - timedelta(days=d_ago)
        day = dt.date().isoformat()
        p = root / "projects" / "proj" / f"sess-{idx}.jsonl"
        recs = [
            _user_msg(dt.isoformat(), "hello"),
            _assistant_tool(dt.isoformat(), "Read", {"file_path": str(tmp_path / "f.txt")}, call_id=f"c-{idx}", req_id=f"r-{idx}"),
        ]
        _write_jsonl(p, recs)
        sessions.append((p, dt.timestamp(), "proj"))
        conn.execute(
            "INSERT INTO session_log VALUES (?, ?, ?, ?, ?, ?, ?, 0)",
            (
                str(p),
                json.dumps({day: {"claude-sonnet-4-5": {"requests": 5, "cache_read": 10000}}}),
                json.dumps({day: 5}),
                day,
                day,
                day,
                json.dumps({day: {"skills": {}, "tool_calls": {}}}),
            ),
        )
    today = now.date().isoformat()
    for sk in used_skills:
        conn.execute("INSERT INTO skill_daily VALUES (?, ?, 1)", (today, sk))
    conn.commit()
    conn.close()

    components = {
        "skills": {"names": list(skill_names), "count": len(skill_names), "tokens": len(skill_names) * 100, "name_to_dir": {}, "dir_to_name": {}},
        "skills_detail": {n: {"frontmatter_tokens": 100} for n in skill_names},
    }

    def _parse(path):
        if parsed_override is not None:
            return parsed_override(path)
        return measure._parse_session_jsonl(path)

    facade = SimpleNamespace(
        CLAUDE_DIR=root,
        HOME=tmp_path,
        SETTINGS_PATH=root / "settings.json",
        SNAPSHOT_DIR=root / "snap",
        datetime=datetime,
        timedelta=timedelta,
        detect_runtime=lambda: "claude",
        _same_path=measure._same_path,
        measure_components=lambda: components,
        _collect_management_data=lambda **kw: {},
        _open_trends_db_readonly=lambda **kw: sqlite3.connect(db),
        _find_all_jsonl_files=lambda **kw: sessions,
        _find_subagent_jsonl_files=lambda path: [],
        _parse_session_jsonl=_parse,
    )
    monkeypatch.setattr(apply_safe.limit_units, "_resolve_card", lambda *a, **kw: {"cache_read": 0.1, "cache_write_1h": 2.0, "input": 1.0, "output": 1.0})
    monkeypatch.setattr(apply_safe.limit_units, "limit_units", lambda *a, **kw: {"priced": True, "units": 100.0, "unpriced_tokens": 0})
    monkeypatch.setattr(apply_safe.transcript_product, "from_facade", lambda *a, **kw: {"listing": {"at_cap": False}, "unused_connectors": [], "incomplete": False})
    monkeypatch.setattr(apply_safe.autocompact_advice, "plan_item", lambda _: None)
    return facade


# ---------------------------------------------------------------------------
# Finding 1: Incomplete history becomes zero
# ---------------------------------------------------------------------------

def test_f1_first_day_install_old_skill_dirs_never_preselected(tmp_path, monkeypatch):
    """First-day install with 3 old skill dirs and 1 day of activity must propose 0 archives."""
    facade = _seed_apply_safe_env(tmp_path, monkeypatch, days_ago_list=[0])
    plan = apply_safe.build_plan(facade)
    skill_items = [i for i in plan["items"] if i["kind"] in ("unused_skill", "duplicate_skill")]
    assert skill_items == []


def test_f1_incomplete_parse_rejected_in_live_usage_and_plan(tmp_path, monkeypatch):
    """A parsed transcript marked incomplete=True must make live usage unknown (None)."""
    facade = _seed_apply_safe_env(
        tmp_path, monkeypatch, days_ago_list=[31, 0],
        parsed_override=lambda path: {
            "incomplete": True,
            "skills_used": {},
            "tool_calls": {},
            "daily_metrics": {datetime.now(timezone.utc).date().isoformat(): {"skills": {}, "tool_calls": {}}},
        },
    )
    cutoff = (datetime.now(timezone.utc) - timedelta(days=30)).date().isoformat()
    assert apply_safe._live_usage(facade, cutoff) is None
    plan = apply_safe.build_plan(facade)
    assert [i for i in plan["items"] if i["kind"] in ("unused_skill", "unused_mcp")] == []


def test_f1_exact_30_day_boundary_29d_observing_30d_eligible(tmp_path, monkeypatch):
    """29 observed days must NOT qualify; >= 30 observed days with complete history qualifies."""
    facade_29 = _seed_apply_safe_env(tmp_path / "d29", monkeypatch, days_ago_list=[29, 0], skill_names=("stale",))
    plan_29 = apply_safe.build_plan(facade_29)
    assert [i["id"] for i in plan_29["items"] if i["kind"] == "unused_skill"] == []

    facade_30 = _seed_apply_safe_env(tmp_path / "d30", monkeypatch, days_ago_list=[30, 15, 0], skill_names=("stale",))
    plan_30 = apply_safe.build_plan(facade_30)
    assert [i["id"] for i in plan_30["items"] if i["kind"] == "unused_skill"] == ["unused_skill:stale"]


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="no per-process time zone")
@pytest.mark.parametrize("zone", ["XXX-14", "XXX12"])  # one of them is on another date than UTC at any hour
def test_f1_the_30_days_are_the_users_own_days(monkeypatch, zone):
    from _measure import usage_coverage

    monkeypatch.setenv("TZ", zone)
    time.tzset()
    try:
        for days, state in ((29, usage_coverage.STATE_OBSERVING), (30, usage_coverage.STATE_COMPLETE_ZERO)):
            day = (datetime.now() - timedelta(days=days)).date().isoformat()
            for now in (None, datetime.now()):
                conn = sqlite3.connect(":memory:")
                conn.execute("CREATE TABLE session_log (parent_daily_usage_json TEXT, date TEXT)")
                conn.execute("INSERT INTO session_log VALUES (?, ?)", (json.dumps({day: {"m": {"requests": 1}}}), day))
                cov = usage_coverage.db_observed_history(conn, days=30, now=now)
                assert (cov["state"], cov["span_days"]) == (state, days)
    finally:
        monkeypatch.undo()
        time.tzset()


def test_f1_prefix_cost_missing_uses_or_short_history_is_unknown():
    """prefix_cost must treat missing usage or <30d observed history as unknown, never unused_here=True."""
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE session_log (session_id TEXT, parent_daily_usage_json TEXT, daily_calls_json TEXT)")
    today = datetime.now().date().isoformat()
    conn.execute(
        "INSERT INTO session_log VALUES ('s1', ?, ?)",
        (json.dumps({today: {"claude-opus-5-5": {"fresh_input": 1000, "output": 1000, "cache_read": 100000, "cache_create_1h": 10000, "requests": 5}}}), json.dumps({today: 5})),
    )
    inv = [{"name": "srv_a", "kind": "mcp_server", "tokens": 5000}]
    # Missing usage_counts -> must be unknown, never unused_here=True
    rep = prefix_cost.prefix_cost_report(measure, conn, days=30, inventory=inv)
    row = rep["all_components"][0]
    assert row["unused_here"] is False
    assert row["proposed_fix"] is None
    assert "used 0 times" not in row["summary_line"]
    # Even with explicit 0, 1 day of observed history is not 30 days
    rep2 = prefix_cost.prefix_cost_report(measure, conn, days=30, inventory=inv, usage_counts={"srv_a": 0})
    row2 = rep2["all_components"][0]
    assert row2["unused_here"] is False
    assert row2["proposed_fix"] is None


# ---------------------------------------------------------------------------
# Finding 2: Slash commands (all 4+ formats, no false positives on prose/listing)
# ---------------------------------------------------------------------------

def test_f2_slash_command_all_four_formats_counted(tmp_path, monkeypatch):
    """All 4 slash-command formats must increment skill usage."""
    root = _setup_claude_home(tmp_path, monkeypatch, skill_names=("review",))
    ts = "2026-12-20T10:00:00Z"
    p = _write_jsonl(root / "projects" / "p" / "slash.jsonl", [
        _user_msg(ts, "<command-name>/review</command-name><command-args>pr 1</command-args>"),
        _user_msg(ts, "<command-name>/review</command-name>"),
        _user_msg(ts, "<command-message>review</command-message>\n<command-name>/review</command-name>\n<command-args></command-args>"),
        _user_msg(ts, [
            {"type": "text", "text": "<command-message>review</command-message>"},
            {"type": "text", "text": "<command-name>/review</command-name>"},
        ]),
        _user_msg(ts, "/review check this diff"),
    ])
    parsed = measure._parse_session_jsonl(p)
    assert parsed is not None
    assert parsed["skills_used"].get("review", 0) == 5


def test_f2_slash_command_pasted_prose_and_listing_not_counted(tmp_path, monkeypatch):
    """Pasted prose, tool_result echoes, and skill_listing attachments must not count as use."""
    root = _setup_claude_home(tmp_path, monkeypatch, skill_names=("review",))
    ts = "2026-12-20T10:00:00Z"
    p = _write_jsonl(root / "projects" / "p" / "noise.jsonl", [
        {"type": "attachment", "timestamp": ts, "attachment": {"type": "skill_listing", "isInitial": True, "content": "- review: Code review skill"}},
        _user_msg(ts, "Earlier we talked about /review and <command-name>/review</command-name> in docs"),
        _user_msg(ts, [{"type": "tool_result", "tool_use_id": "t1", "content": "<command-name>/review</command-name><command-args></command-args>"}]),
    ])
    parsed = measure._parse_session_jsonl(p)
    assert parsed is not None
    assert parsed["skills_used"].get("review", 0) == 0


# ---------------------------------------------------------------------------
# Finding 3: Identity resolution + ambiguity + inventory generation
# ---------------------------------------------------------------------------

def test_f3_plugin_only_slash_command_preserved(tmp_path, monkeypatch):
    """Plugin-only /pkg:review must be recorded even without a matching local skill."""
    root = _setup_claude_home(tmp_path, monkeypatch, skill_names=(), plugin_skills=(("pkg", "review"),))
    p = _write_jsonl(root / "projects" / "p" / "plug.jsonl", [
        _user_msg("2026-12-20T10:00:00Z", "<command-name>/pkg:review</command-name>"),
    ])
    parsed = measure._parse_session_jsonl(p)
    assert parsed is not None
    assert parsed["skills_used"].get("pkg:review", 0) == 1


def test_f3_qualified_skill_call_protects_local_bare_name(tmp_path, monkeypatch):
    """Skill('pkg:review') must protect local 'review' while leaving truly unused 'other' visible as never_used."""
    root = _setup_claude_home(tmp_path, monkeypatch, skill_names=("review", "other"), plugin_skills=(("pkg", "review"),))
    ts = datetime.now(timezone.utc).isoformat()
    _write_jsonl(root / "projects" / "p" / "s1.jsonl", [
        _user_msg(ts, "run review"),
        _assistant_tool(ts, "Skill", {"skill": "pkg:review"}),
    ])
    measure.collect_sessions(days=30, quiet=True)
    trends = measure._collect_trends_data(days=30)
    assert "review" not in trends["skills"]["never_used"]
    assert "other" in trends["skills"]["never_used"]
    _, unused_count = measure._unused_skill_overhead_tokens(days=30)
    assert unused_count == 1


def test_f3_renamed_skill_aliases_preserve_historical_identity(tmp_path, monkeypatch):
    """A renamed skill declaring prior names in frontmatter aliases/previous_names stays protected."""
    root = _setup_claude_home(tmp_path, monkeypatch, skill_names=("idle-skill",))
    sdir = root / "skills" / "code-review-v2"
    sdir.mkdir(parents=True)
    (sdir / "SKILL.md").write_text(
        "---\nname: code-review-v2\nprevious_names:\n  - legacy-review\ndescription: renamed skill\n---\nbody\n",
        encoding="utf-8",
    )
    _clear_caches()
    ts = datetime.now(timezone.utc).isoformat()
    _write_jsonl(root / "projects" / "p" / "ren.jsonl", [
        _user_msg(ts, "<command-name>/legacy-review</command-name>"),
        _assistant_tool(ts, "Read", {"file_path": str(tmp_path / "x")}),
    ])
    measure.collect_sessions(days=30, quiet=True)
    trends = measure._collect_trends_data(days=30)
    assert "code-review-v2" not in trends["skills"]["never_used"]
    assert "idle-skill" in trends["skills"]["never_used"]


def test_f3_global_and_project_alias_collision_protects_both(tmp_path, monkeypatch):
    """Global and project skills sharing frontmatter name must not overwrite each other."""
    root = _setup_claude_home(tmp_path, monkeypatch)
    gdir = root / "skills" / "global-rev"
    gdir.mkdir(parents=True)
    (gdir / "SKILL.md").write_text("---\nname: review\ndescription: global\n---\n", encoding="utf-8")
    pdir = tmp_path / ".claude" / "skills" / "proj-rev"
    pdir.mkdir(parents=True)
    (pdir / "SKILL.md").write_text("---\nname: review\ndescription: project\n---\n", encoding="utf-8")
    _clear_caches()
    comp = measure.measure_components()
    # Both global-rev and proj-rev must be associated with alias 'review'
    ts = datetime.now(timezone.utc).isoformat()
    _write_jsonl(root / "projects" / "p" / "s1.jsonl", [
        _user_msg(ts, "/review"),
        _assistant_tool(ts, "Read", {"file_path": str(tmp_path / "x")}),
    ])
    measure.collect_sessions(days=30, quiet=True)
    trends = measure._collect_trends_data(days=30)
    assert "global-rev" not in trends["skills"]["never_used"]
    assert "proj-rev" not in trends["skills"]["never_used"]
    assert comp["skills"]["name_to_dir"]["review"] == "global-rev"


def test_f3_report_work_cache_invalidates_on_inventory_change(tmp_path, monkeypatch):
    """Cached _parse_session_jsonl under report_work must refresh when skill inventory changes."""
    root = _setup_claude_home(tmp_path, monkeypatch, skill_names=())
    p = _write_jsonl(root / "projects" / "p" / "inv.jsonl", [
        _user_msg("2026-12-20T10:00:00Z", "<command-name>/newskill</command-name>"),
    ])
    first = report_work.guarded(lambda: measure._parse_session_jsonl(p))()
    assert first["skills_used"].get("newskill", 0) == 0

    # Now install newskill without modifying the transcript
    sdir = root / "skills" / "newskill"
    sdir.mkdir(parents=True)
    (sdir / "SKILL.md").write_text("---\nname: newskill\ndescription: added\n---\n", encoding="utf-8")
    _clear_caches()
    second = report_work.guarded(lambda: measure._parse_session_jsonl(p))()
    assert second["skills_used"].get("newskill", 0) == 1


# ---------------------------------------------------------------------------
# Finding 4: Indirect use + Delegated usage + duplicate tool IDs
# ---------------------------------------------------------------------------

def test_f4_indirect_use_read_frontmatter_shell_and_result_only(tmp_path, monkeypatch):
    """SKILL.md Read, frontmatter load, shell script execution, and result-only evidence count."""
    root = _setup_claude_home(tmp_path, monkeypatch, skill_names=("rel-read", "rel-fm", "rel-sh", "rel-res"))
    ts = "2026-12-20T10:00:00Z"
    p = _write_jsonl(root / "projects" / "p" / "indirect.jsonl", [
        _assistant_tool(ts, "Read", {"file_path": str(root / "skills" / "rel-read" / "SKILL.md")}, call_id="c1", req_id="r1"),
        {"type": "user", "timestamp": ts, "isMeta": True, "message": {"role": "user", "content": f"Base directory for this skill: {root}/skills/rel-fm\n---\nname: rel-fm\n---"}},
        _assistant_tool(ts, "Bash", {"command": f"python3 {root}/skills/rel-sh/scripts/run.py"}, call_id="c2", req_id="r2"),
        _user_msg(ts, [{"type": "tool_result", "tool_use_id": "compacted-id", "content": "Launching skill: rel-res"}]),
    ])
    parsed = measure._parse_session_jsonl(p)
    assert parsed is not None
    for name in ("rel-read", "rel-fm", "rel-sh", "rel-res"):
        assert parsed["skills_used"].get(name, 0) >= 1, f"missed indirect use of {name}"


def test_f4_cleanup_targets_dependencies_protect_scripts_and_hooks(tmp_path, monkeypatch):
    """Skill referenced in a hook or script must be protected while unreferenced skill stays eligible."""
    root = _setup_claude_home(tmp_path, monkeypatch, skill_names=("hooked-skill", "scripted-skill", "plain-skill"))
    (root / "settings.json").write_text(json.dumps({
        "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "python3 ~/.claude/skills/hooked-skill/run.py"}]}]}
    }), encoding="utf-8")
    helper = root / "scripts" / "driver.py"
    helper.parent.mkdir(parents=True, exist_ok=True)
    helper.write_text("#!/usr/bin/env python3\nPATH = 'skills/scripted-skill/SKILL.md'\n", encoding="utf-8")
    scope, data = cleanup_targets.snapshot(measure)
    docs = cleanup_targets.dependencies(measure, data)
    assert cleanup_targets.skill_target(measure, "hooked-skill", scope, data, docs) is None
    assert cleanup_targets.skill_target(measure, "scripted-skill", scope, data, docs) is None
    assert cleanup_targets.skill_target(measure, "plain-skill", scope, data, docs) is not None


def test_f4_delegated_child_mcp_tool_calls_and_slash_commands_preserved(tmp_path, monkeypatch):
    """Child MCP tool_calls must reach daily_metrics; child slash commands must reach lifetime skills."""
    root = _setup_claude_home(tmp_path, monkeypatch, skill_names=("child-slash",))
    ts = "2026-12-20T10:00:00Z"
    sid = "11111111-1111-1111-1111-111111111111"
    parent = _write_jsonl(root / "projects" / "p" / f"{sid}.jsonl", [
        _user_msg(ts, "delegate this"),
        _assistant_tool(ts, "Agent", {"subagent_type": "Explore"}, call_id="pa-1", req_id="pr-1"),
    ])
    child = _write_jsonl(root / "projects" / "p" / sid / "subagents" / "agent-1.jsonl", [
        _user_msg(ts, "<command-name>/child-slash</command-name>"),
        _assistant_tool(ts, "mcp__childsrv__query", {"q": "x"}, call_id="ca-1", req_id="cr-1"),
    ])
    parsed = measure._parse_session_jsonl(parent)
    dm = measure._session_daily_metrics(parsed, [child])
    day = next(iter(dm))
    assert dm[day]["tool_calls"].get("mcp__childsrv__query", 0) >= 1
    sub_skills, _ = measure._extract_skills_and_agents_from_subagent(child)
    assert sub_skills.get("child-slash", 0) >= 1


def test_f4_duplicate_tool_use_id_not_double_counted(tmp_path, monkeypatch):
    """Repeated tool_use blocks sharing an id must count once, not twice."""
    root = _setup_claude_home(tmp_path, monkeypatch, skill_names=("dedup",))
    ts = "2026-12-20T10:00:00Z"
    chunk = _assistant_tool(ts, "Skill", {"skill": "dedup"}, call_id="toolu_same", req_id="req-1")
    p = _write_jsonl(root / "projects" / "p" / "dup.jsonl", [chunk, chunk])
    parsed = measure._parse_session_jsonl(p)
    assert parsed["skills_used"].get("dedup") == 1
    sub_skills, _ = measure._extract_skills_and_agents_from_subagent(p)
    assert sub_skills.get("dedup") == 1


# ---------------------------------------------------------------------------
# Finding 5: Session coverage holes
# ---------------------------------------------------------------------------

def test_f5_old_parent_with_fresh_child_and_orphaned_sidechain_discovered(tmp_path, monkeypatch):
    """Old parent with fresh subagent AND orphaned subagent without parent must be found."""
    root = _setup_claude_home(tmp_path, monkeypatch)
    now = time.time()
    old = now - 45 * 86400
    sid1 = "22222222-2222-2222-2222-222222222222"
    parent = _write_jsonl(root / "projects" / "p" / f"{sid1}.jsonl", [_user_msg("2026-10-01T00:00:00Z", "old")])
    os.utime(parent, (old, old))
    child = _write_jsonl(root / "projects" / "p" / sid1 / "subagents" / "agent-fresh.jsonl", [_user_msg("2026-12-20T00:00:00Z", "fresh")])
    os.utime(child, (now, now))

    sid2 = "33333333-3333-3333-3333-333333333333"
    orphan = _write_jsonl(root / "projects" / "p" / sid2 / "subagents" / "agent-orphan.jsonl", [_user_msg("2026-12-20T00:00:00Z", "orphan")])
    os.utime(orphan, (now, now))

    found_paths = {row[0] for row in measure._find_all_jsonl_files(days=30)}
    assert parent in found_paths
    assert orphan in found_paths


def test_f5_sibling_copy_exclusive_skill_survives_merge(tmp_path, monkeypatch):
    """A skill exclusive to a losing sibling transcript copy must survive merging."""
    root = _setup_claude_home(tmp_path, monkeypatch, skill_names=("copy-only",))
    sid = "44444444-4444-4444-4444-444444444444"
    ts = datetime.now(timezone.utc).isoformat()
    # Winner copy has more messages/tokens, no skill call
    winner = _write_jsonl(root / "projects" / "proj-a" / f"{sid}.jsonl", [
        _user_msg(ts, "turn 1"),
        _assistant_tool(ts, "Read", {"file_path": "/x"}, call_id="w1", req_id="wr1"),
        _user_msg(ts, "turn 2"),
        _assistant_tool(ts, "Read", {"file_path": "/y"}, call_id="w2", req_id="wr2"),
    ])
    # Sibling copy has fewer messages but has the exclusive Skill call
    _write_jsonl(root / "projects" / "proj-b" / f"{sid}.jsonl", [
        _user_msg(ts, "turn 1"),
        _assistant_tool(ts, "Skill", {"skill": "copy-only"}, call_id="s1", req_id="sr1"),
    ])
    ev = history_rebuild.scan(measure, winner, False)
    assert ev is not None
    assert ev[1]["skills_used"].get("copy-only", 0) >= 1
    trends_live = measure._collect_trends_from_jsonl(days=30)
    assert "copy-only" not in trends_live["skills"]["never_used"]


def test_f5_capped_collect_marks_coverage_partial_and_blocks_apply_safe(tmp_path, monkeypatch):
    """When collect_sessions hits _COLLECT_MAX_PER_RUN cap, coverage is partial so apply_safe proposes nothing."""
    root = _setup_claude_home(tmp_path, monkeypatch, skill_names=("stale",))
    old_ts = time.time() - 45 * 86400
    os.utime(root / "skills" / "stale", (old_ts, old_ts))
    os.utime(root / "settings.json", (old_ts, old_ts))
    now = datetime.now(timezone.utc)
    for i, d_ago in enumerate((31, 15, 0)):
        ts = (now - timedelta(days=d_ago)).isoformat()
        _write_jsonl(root / "projects" / "p" / f"cap-{i}.jsonl", [
            _user_msg(ts, f"msg {i}"),
            _assistant_tool(ts, "Read", {"file_path": "/a"}, call_id=f"c{i}", req_id=f"r{i}"),
        ])
    monkeypatch.setattr(measure, "_COLLECT_MAX_PER_RUN", 1)
    monkeypatch.setattr(measure, "_collect_drain_mode", lambda: None)
    measure.collect_sessions(days=60, quiet=True)
    monkeypatch.setattr(apply_safe.transcript_product, "from_facade", lambda *a, **kw: {"listing": {"at_cap": False}, "unused_connectors": [], "incomplete": False})
    monkeypatch.setattr(apply_safe.autocompact_advice, "plan_item", lambda _: None)
    plan = apply_safe.build_plan(measure)
    assert [i for i in plan["items"] if i["kind"] in ("unused_skill", "unused_mcp")] == []


# ---------------------------------------------------------------------------
# Finding 6: MCP evidence parity
# ---------------------------------------------------------------------------

def test_f6_reused_call_id_across_sessions_does_not_suppress_second_server(tmp_path):
    """Reusing tool_use id across two sessions must protect both servers while reporting a truly unused control."""
    now = datetime(2026, 12, 20, tzinfo=timezone.utc)
    ts = "2026-12-18T10:00:00Z"
    s1 = _write_jsonl(tmp_path / "s1.jsonl", [
        {"type": "attachment", "timestamp": ts, "attachment": {"type": "deferred_tools_delta", "addedNames": ["mcp__alpha__op", "mcp__gamma__op"], "addedLines": ["mcp__alpha__op", "mcp__gamma__op"]}},
        _assistant_tool(ts, "mcp__alpha__op", {}, call_id="shared-id"),
    ])
    s2 = _write_jsonl(tmp_path / "s2.jsonl", [
        {"type": "attachment", "timestamp": ts, "attachment": {"type": "deferred_tools_delta", "addedNames": ["mcp__beta__op"], "addedLines": ["mcp__beta__op"]}},
        _assistant_tool(ts, "mcp__beta__op", {}, call_id="shared-id"),
    ])
    res = transcript_product.scan([s1, s2], now=now)
    assert [x["server"] for x in res["unused_connectors"]] == ["gamma"]


def test_f6_dash_underscore_mcp_normalization_consistent(tmp_path):
    """Dash and underscore MCP server variants normalize identically while leaving an unused control reported."""
    now = datetime(2026, 12, 20, tzinfo=timezone.utc)
    ts = "2026-12-18T10:00:00Z"
    p = _write_jsonl(tmp_path / "dash.jsonl", [
        {"type": "attachment", "timestamp": ts, "attachment": {"type": "mcp_instructions_delta", "addedNames": ["my-server", "idle-srv"], "addedBlocks": ["instructions text here", "idle instructions here"]}},
        _assistant_tool(ts, "mcp__my_server__ping", {}, call_id="c1"),
    ])
    res = transcript_product.scan([p], now=now)
    assert [x["server"] for x in res["unused_connectors"]] == ["idle-srv"]


def test_f6_toolsearch_multiserver_resources_prompts_count_as_use(tmp_path):
    """Single ToolSearch, resources, and prompts each protect their server (non-vacuous with idle control); multi-server and unmatched ToolSearch fail closed."""
    now = datetime(2026, 12, 20, tzinfo=timezone.utc)
    ts = "2026-12-18T10:00:00Z"
    # Case A: single-server ToolSearch, MCP resource read, and MCP prompt slash command protect their own servers while `idle` stays unused
    p_direct = _write_jsonl(tmp_path / "mcp_direct.jsonl", [
        {"type": "attachment", "timestamp": ts, "attachment": {
            "type": "deferred_tools_delta",
            "addedNames": ["mcp__one__a", "mcp__res__d", "mcp__prm__e", "mcp__idle__z"],
            "addedLines": ["mcp__one__a", "mcp__res__d", "mcp__prm__e", "mcp__idle__z"],
        }},
        _assistant_tool(ts, "ToolSearch", {"query": "one"}, call_id="ts1", req_id="r1"),
        _user_msg(ts, [{"type": "tool_result", "tool_use_id": "ts1", "content": [{"type": "tool_reference", "tool_name": "mcp__one__a"}]}]),
        _assistant_tool(ts, "ReadMcpResourceTool", {"server": "res", "uri": "res://doc"}, call_id="ts3", req_id="r3"),
        _user_msg(ts, "<command-name>/mcp__prm__hello</command-name>"),
    ])
    res_direct = transcript_product.scan([p_direct], now=now)
    assert [x["server"] for x in res_direct["unused_connectors"]] == ["idle"]

    # Case B: multi-server ToolSearch and unmatched ToolSearch outside 7-day sample fail closed (no false unused)
    ts_old_search = "2026-12-05T10:00:00Z"  # 15 days ago: outside 7-day sample, inside 30-day window
    p_multi = _write_jsonl(tmp_path / "mcp_multi.jsonl", [
        {"type": "attachment", "timestamp": ts, "attachment": {
            "type": "deferred_tools_delta",
            "addedNames": ["mcp__two__b", "mcp__three__c"],
            "addedLines": ["mcp__two__b", "mcp__three__c"],
        }},
        _assistant_tool(ts_old_search, "ToolSearch", {"query": "multi"}, call_id="ts2", req_id="r2"),
        _user_msg(ts_old_search, [{"type": "tool_result", "tool_use_id": "ts2", "content": [
            {"type": "tool_reference", "tool_name": "mcp__two__b"},
            {"type": "tool_reference", "tool_name": "mcp__three__c"},
        ]}]),
    ])
    res_multi = transcript_product.scan([p_multi], now=now)
    assert res_multi["unused_connectors"] == []


# ---------------------------------------------------------------------------
# Finding 7: Codex dual path, stale recs, dashboard.html, lifecycle, parity
# ---------------------------------------------------------------------------

def test_f7_codex_savings_without_db_returns_zero_unused(tmp_path, monkeypatch):
    """Codex without a DB must not classify installed skills as unused."""
    monkeypatch.setattr(measure, "detect_runtime", lambda: "codex")
    monkeypatch.setattr(measure, "TRENDS_DB", tmp_path / "missing.db")
    monkeypatch.setattr(measure, "_cached_measure_components", lambda: {
        "skills": {"names": ["sk1", "sk2"], "count": 2, "tokens": 200, "name_to_dir": {}},
    })
    assert measure._unused_skill_overhead_tokens(days=30) == (0, 0)


def test_f7_codex_mcp_audit_unreadable_and_normalized(tmp_path, monkeypatch):
    """Codex MCP audit must normalize dash/underscore and never count unreadable files as scanned."""
    codex_dir = tmp_path / ".codex"
    codex_dir.mkdir()
    (codex_dir / "config.toml").write_text(
        '[mcp_servers.my-docs]\ncommand = "npx"\n\n[mcp_servers.unused_one]\ncommand = "npx"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("CODEX_HOME", str(codex_dir))
    monkeypatch.setattr(measure, "HOME", tmp_path)

    # Case A: dash vs underscore match (non-vacuous: unused_one must still be flagged)
    log = _write_jsonl(codex_dir / "sessions" / "r1.jsonl", [
        {"type": "response_item", "timestamp": "2026-11-15T00:00:00Z", "payload": {"type": "function_call", "name": "mcp__my_docs__search"}},
    ])
    findings = subscription_audits.audit_codex_mcp_unused(measure, cwd=tmp_path, session_files=[log])
    assert findings, "expected unused_one to be reported"
    names = [u["name"] for u in findings[0]["unused_servers"]]
    assert "my-docs" not in names
    assert "unused_one" in names

    # Case B: unreadable file must NOT be counted as scanned (coverage unknown -> [])
    unreadable = codex_dir / "sessions" / "unreadable.jsonl"
    unreadable.write_text('{"type":"session_meta"}\n', encoding="utf-8")
    os.chmod(unreadable, 0o000)
    try:
        # Windows has no geteuid, and chmod does not make a file unreadable there.
        if hasattr(os, "geteuid") and os.geteuid() != 0:
            assert subscription_audits.audit_codex_mcp_unused(measure, cwd=tmp_path, session_files=[log, unreadable]) == []
    finally:
        os.chmod(unreadable, 0o600)


def test_f7_seven_day_trends_not_claimed_30d_and_commands_not_labeled_unused(tmp_path, monkeypatch):
    """7-day dashboard must not feed coach claiming 30 days; >30 commands without usage must not say 'Archive unused commands'."""
    _setup_claude_home(tmp_path, monkeypatch)
    names = [f"sk-{i}" for i in range(25)]
    components = {
        "skills": {"count": 25, "tokens": 5000, "names": names},
        "skills_detail": {n: {"frontmatter_tokens": 200} for n in names},
        "commands": {"count": 35, "tokens": 1750, "names": [f"cmd-{i}" for i in range(35)]},
        "hooks": {"configured": True, "names": ["SessionEnd"]},
    }
    trends_7d = {"period_days": 7, "skills": {"never_used": names}}
    coach = measure.generate_coach_data(components=components, trends=trends_7d)
    for pat in coach["patterns_bad"]:
        assert "in 30 days" not in pat.get("detail", "")
    plan_md, _ = measure.generate_auto_recommendations(components, trends=trends_7d, days=7)
    assert "Archive unused commands" not in plan_md


def test_f7_next_actions_invalidates_stale_cached_plan(tmp_path, monkeypatch):
    """Cached next_apply_plan.json must be invalidated when underlying evidence changes."""
    root = _setup_claude_home(tmp_path, monkeypatch, skill_names=("sk1",))
    snap = root / "snap"
    snap.mkdir(parents=True, exist_ok=True)
    stale_plan = {
        "computed_at": datetime.now(timezone.utc).isoformat(),
        "plan": {
            "items": [{"id": "unused_skill:sk1", "kind": "unused_skill", "label": "Archive skill sk1", "net_usd_month": 2.0}],
            "total_net_usd_month": 2.0,
        },
    }
    (snap / next_actions.PLAN_NAME).write_text(json.dumps(stale_plan), encoding="utf-8")
    # Evidence changed (no matching evidence_stamp or new transcript exists)
    _write_jsonl(root / "projects" / "p" / "fresh.jsonl", [_user_msg(datetime.now(timezone.utc).isoformat(), "/sk1")])
    report, complete = next_actions._foreground_report(measure)
    assert not any(item.get("id") == "unused_skill:sk1" for item in report.get("items", []))


def test_f7_dashboard_html_removes_direct_archive_shell_bypass():
    """dashboard.html must not emit a raw mv '$HOME/.claude/skills/' shell bypass."""
    html = (REPO / "skills" / "token-optimizer" / "assets" / "dashboard.html").read_text(encoding="utf-8")
    assert 'mv "$HOME/.claude/skills/"' not in html
    assert 'id="skill-archive-btn"' not in html


def test_f7_lifecycle_plugin_recovery_detects_slash_and_agent_only_use(tmp_path, monkeypatch):
    """Settings plugin recovery must detect plugin slash-only and agent-only use."""
    root = _setup_claude_home(tmp_path, monkeypatch, plugin_skills=(("slashplug", "do"), ("agentplug", "worker")))
    ts = datetime.now(timezone.utc).isoformat()
    _write_jsonl(root / "projects" / "p" / "rec.jsonl", [
        _user_msg(ts, "<command-name>/slashplug:do</command-name>"),
        _assistant_tool(ts, "Agent", {"subagent_type": "agentplug:worker"}, call_id="ag1", req_id="r1"),
    ])
    reconstructed = measure._settings_reconstruct_enabled_plugins()
    assert reconstructed is not None
    assert "slashplug@mkt" in reconstructed
    assert "agentplug@mkt" in reconstructed


def test_f7_differential_parity_live_db_and_replay_idempotency(tmp_path, monkeypatch):
    """Live JSONL trends, DB trends, savings, and replay twice must produce identical usage classification."""
    root = _setup_claude_home(tmp_path, monkeypatch, skill_names=("used-slash", "used-read", "idle-skill"))
    now = datetime.now(timezone.utc)
    ts_old = (now - timedelta(days=31)).isoformat()
    ts_now = now.isoformat()
    _write_jsonl(root / "projects" / "p" / "s-old.jsonl", [
        _user_msg(ts_old, "baseline"),
        _assistant_tool(ts_old, "Read", {"file_path": str(tmp_path / "a.txt")}, call_id="b1", req_id="rb1"),
    ])
    _write_jsonl(root / "projects" / "p" / "s-now.jsonl", [
        _user_msg(ts_now, "<command-name>/used-slash</command-name>"),
        _assistant_tool(ts_now, "Read", {"file_path": str(root / "skills" / "used-read" / "SKILL.md")}, call_id="b2", req_id="rb2"),
    ])
    live = measure._collect_trends_from_jsonl(days=30)
    measure.collect_sessions(days=60, quiet=True)
    db1 = measure._collect_trends_data(days=30)
    # Replay collect twice: counts must stay identical (idempotent)
    measure.collect_sessions(days=60, quiet=True)
    db2 = measure._collect_trends_data(days=30)
    assert live["skills"]["never_used"] == db1["skills"]["never_used"] == db2["skills"]["never_used"] == ["idle-skill"]
    assert db1["skills"]["used"] == db2["skills"]["used"]


def test_f7_corrupt_transcript_fails_closed_in_live_trends_and_state_machine(tmp_path, monkeypatch):
    """Corrupt JSONL must mark live trends coverage_incomplete and reach every coverage state cleanly."""
    from _measure import usage_coverage

    root = _setup_claude_home(tmp_path, monkeypatch, skill_names=("idle-skill",))
    bad = root / "projects" / "p" / "corrupt.jsonl"
    bad.parent.mkdir(parents=True, exist_ok=True)
    bad.write_text(
        json.dumps(_user_msg(datetime.now(timezone.utc).isoformat(), "hello")) + "\n{truncated json\n",
        encoding="utf-8",
    )
    live = measure._collect_trends_from_jsonl(days=30)
    assert live["coverage_incomplete"] is True
    assert live["skills"]["never_used"] == []

    # Verify every state in usage_coverage.VALID_STATES is reachable (non-vacuous).
    now = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
    reached = set()
    # UNKNOWN (incomplete live)
    reached.add(usage_coverage.assess_window_coverage({"incomplete": False, "all_days": [], "reasons": []}, None, days=30, now=now)["state"])
    # OBSERVING (10d observed)
    reached.add(usage_coverage.assess_window_coverage(
        {"incomplete": False, "all_days": ["2026-12-10", "2026-12-20"], "observed_days": ["2026-12-10", "2026-12-20"], "earliest_day": "2026-12-10", "span_days": 10, "reasons": []},
        {"complete": True, "observed_days": ["2026-12-10", "2026-12-20"], "earliest_day": "2026-12-10", "earliest_ts": "2026-12-10T12:00:00+00:00"},
        days=30, now=now,
    )["state"])
    # COMPLETE_ZERO (30d observed)
    reached.add(usage_coverage.assess_window_coverage(
        {"incomplete": False, "all_days": ["2026-11-20", "2026-12-20"], "observed_days": ["2026-11-20", "2026-12-20"], "earliest_day": "2026-11-20", "span_days": 30, "reasons": []},
        {"complete": True, "observed_days": ["2026-11-20", "2026-12-20"], "earliest_day": "2026-11-20", "earliest_ts": "2026-11-20T12:00:00+00:00"},
        days=30, now=now,
    )["state"])
    # USED and AMBIGUOUS via prefix_cost_report
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE session_log (session_id TEXT, parent_daily_usage_json TEXT, daily_calls_json TEXT)")
    conn.execute("INSERT INTO session_log VALUES ('s1', ?, ?)", (json.dumps({"2026-11-20": {"claude-opus-5-5": {"requests": 2}}, "2026-12-20": {"claude-opus-5-5": {"requests": 2}}}), json.dumps({"2026-11-20": 2, "2026-12-20": 2})))
    rep = prefix_cost.prefix_cost_report(
        measure, conn, days=30, coverage_complete=True,
        inventory=[
            {"name": "used_item", "kind": "skill", "tokens": 100, "uses": 3},
            {"name": "ambig_item", "kind": "skill", "tokens": 100, "uses": 0, "usage_status": usage_coverage.STATE_AMBIGUOUS},
        ],
    )
    for row in rep["all_components"]:
        reached.add(row["usage_status"])
    assert reached == usage_coverage.VALID_STATES
