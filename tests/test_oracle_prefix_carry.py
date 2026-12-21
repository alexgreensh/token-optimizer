"""Tests for scripts/oracle_prefix_carry.py (aggregates-only prefix carry meter)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import oracle_prefix_carry as opc  # noqa: E402
import oracle_workload_format as fmt  # noqa: E402


def _write_jsonl(path: Path, rows: list[dict]) -> Path:
    path.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
        encoding="utf-8",
    )
    return path


def _claude_session_rows() -> list[dict]:
    """Synthetic Claude session exercising all prefix classes, used & unused tools/MCPs/skills/agents."""
    read_schema = {
        "name": "Read",
        "description": "Read a file from disk with line numbers.",
        "input_schema": {"type": "object", "properties": {"file_path": {"type": "string"}}},
    }
    webfetch_schema = {
        "name": "WebFetch",
        "description": "Fetch a remote URL and convert HTML to markdown content for analysis." * 4,
        "input_schema": {"type": "object", "properties": {"url": {"type": "string"}}},
    }
    custom_private_tool = {
        "name": "InternalSecretLauncher",
        "description": "Private enterprise launcher schema that must never leak into reports." * 3,
        "input_schema": {"type": "object", "properties": {"target": {"type": "string"}}},
    }
    mcp_eager_unused = {
        "name": "mcp__secret_acme_corp__payroll_export",
        "description": "Export sensitive confidential payroll ledgers for secret_acme_corp." * 8,
        "input_schema": {"type": "object", "properties": {"quarter": {"type": "string"}}},
    }
    mcp_eager_used = {
        "name": "mcp__active_tracker__list_issues",
        "description": "List active tracker issues." * 5,
        "input_schema": {"type": "object", "properties": {"project": {"type": "string"}}},
    }
    return [
        {
            "type": "system",
            "subtype": "init",
            "timestamp": "2026-12-20T10:00:00Z",
            "system_prompt": "You are an expert engineering assistant working safely on user repositories." * 3,
            "tools": [read_schema, webfetch_schema, custom_private_tool, mcp_eager_unused, mcp_eager_used],
        },
        {
            "type": "attachment",
            "timestamp": "2026-12-20T10:00:01Z",
            "attachment": {
                "type": "instructions",
                "files": [{"path": "/private/secret/CLAUDE.md", "content": "Always verify tests before reporting." * 4}],
            },
        },
        {
            "type": "attachment",
            "timestamp": "2026-12-20T10:00:01Z",
            "attachment": {
                "type": "hook_additional_context",
                "hookEvent": "SessionStart",
                "content": "Session start hook context banner.",
            },
        },
        {
            "type": "attachment",
            "timestamp": "2026-12-20T10:00:01Z",
            "attachment": {
                "type": "deferred_tools_delta",
                "addedLines": [
                    "mcp__dormant_crm__search_leads Search CRM leads for customer records",
                    "mcp__dormant_crm__update_deal Update CRM deal stage in pipeline",
                    "mcp__active_tracker__create_issue Create issue in active tracker",
                ],
                "removedNames": [],
            },
        },
        {
            "type": "attachment",
            "timestamp": "2026-12-20T10:00:01Z",
            "attachment": {
                "type": "mcp_instructions_delta",
                "addedNames": ["dormant_crm", "active_tracker"],
                "addedBlocks": [
                    "Use dormant_crm for enterprise customer lookups only when requested." * 5,
                    "Use active_tracker for sprint issue tracking." * 2,
                ],
                "removedNames": [],
            },
        },
        {
            "type": "attachment",
            "timestamp": "2026-12-20T10:00:01Z",
            "attachment": {
                "type": "skill_listing",
                "isInitial": True,
                "content": (
                    "Available skills:\n"
                    "- used-skill-alpha: Helpful workflow that gets invoked in this session.\n"
                    "- super-secret-unused-skill: Private unused workflow description that stays uncalled." * 2
                ),
            },
        },
        {
            "type": "attachment",
            "timestamp": "2026-12-20T10:00:01Z",
            "attachment": {
                "type": "agent_listing_delta",
                "addedLines": [
                    "used-reviewer: Reviews diffs for correctness",
                    "secret-unused-agent: Never called specialized auditor agent definition",
                ],
                "removedNames": [],
            },
        },
        # Request 1 (first turn: 1h cache write -> 2.0x reference multiplier)
        {
            "type": "user",
            "timestamp": "2026-12-20T10:00:02Z",
            "message": {"role": "user", "content": "Check active issues and review code."},
        },
        {
            "type": "assistant",
            "requestId": "req-1",
            "timestamp": "2026-12-20T10:00:03Z",
            "message": {
                "id": "msg-1",
                "model": "claude-sonnet-4-20250514",
                "content": [
                    {"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": "a.py"}},
                    {"type": "tool_use", "id": "t2", "name": "mcp__active_tracker__list_issues", "input": {"project": "core"}},
                    {"type": "tool_use", "id": "t3", "name": "Skill", "input": {"skill": "used-skill-alpha"}},
                    {"type": "tool_use", "id": "t4", "name": "Agent", "input": {"subagent_type": "used-reviewer", "prompt": "check"}},
                ],
                "usage": {
                    "input_tokens": 200,
                    "cache_read_input_tokens": 0,
                    "cache_creation_input_tokens": 10000,
                    "cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 10000},
                    "output_tokens": 150,
                },
            },
        },
        {
            "type": "user",
            "timestamp": "2026-12-20T10:00:04Z",
            "message": {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "t1", "content": "print(1)"},
                    {"type": "tool_result", "tool_use_id": "t2", "content": "[]"},
                    {"type": "tool_result", "tool_use_id": "t3", "content": "ok"},
                    {"type": "tool_result", "tool_use_id": "t4", "content": "ok"},
                ],
            },
        },
        # Request 2 (warm cache read -> 0.1x reference multiplier)
        {
            "type": "assistant",
            "requestId": "req-2",
            "timestamp": "2026-12-20T10:00:06Z",
            "message": {
                "id": "msg-2",
                "model": "claude-sonnet-4-20250514",
                "content": [{"type": "text", "text": "All done."}],
                "usage": {
                    "input_tokens": 50,
                    "cache_read_input_tokens": 10500,
                    "cache_creation_input_tokens": 500,
                    "cache_creation": {"ephemeral_5m_input_tokens": 500, "ephemeral_1h_input_tokens": 0},
                    "output_tokens": 80,
                },
            },
        },
        # Request 3 (warm cache read -> 0.1x reference multiplier)
        {
            "type": "assistant",
            "requestId": "req-3",
            "timestamp": "2026-12-20T10:00:08Z",
            "message": {
                "id": "msg-3",
                "model": "claude-sonnet-4-20250514",
                "content": [{"type": "text", "text": "Confirmed."}],
                "usage": {
                    "input_tokens": 20,
                    "cache_read_input_tokens": 11000,
                    "cache_creation_input_tokens": 0,
                    "output_tokens": 40,
                },
            },
        },
    ]


def _codex_session_rows() -> list[dict]:
    """Synthetic Codex session with base/developer instructions and tool definitions."""
    return [
        {
            "type": "session_meta",
            "timestamp": "2026-12-20T11:00:00Z",
            "payload": {
                "cwd": "/private/codex/repo",
                "model": "gpt-5.4",
                "base_instructions": "Codex base instructions text." * 4,
                "developer_instructions": "Developer policy rules for repo." * 4,
                "tools": [
                    {"type": "function", "function": {"name": "exec_command", "parameters": {"type": "object"}}},
                    {"type": "function", "function": {"name": "apply_patch", "parameters": {"type": "object"}}},
                ],
            },
        },
        {
            "type": "response_item",
            "timestamp": "2026-12-20T11:00:01Z",
            "payload": {
                "type": "function_call",
                "call_id": "c1",
                "name": "exec_command",
                "arguments": json.dumps({"cmd": "ls"}),
            },
        },
        {
            "type": "response_item",
            "timestamp": "2026-12-20T11:00:02Z",
            "payload": {"type": "function_call_output", "call_id": "c1", "output": "README.md"},
        },
        {
            "type": "event_msg",
            "timestamp": "2026-12-20T11:00:03Z",
            "payload": {
                "type": "token_count",
                "info": {
                    "total_token_usage": {
                        "input_tokens": 5000,
                        "cached_input_tokens": 4000,
                        "output_tokens": 100,
                    },
                    "last_token_usage": {
                        "input_tokens": 5000,
                        "cached_input_tokens": 4000,
                        "output_tokens": 100,
                    },
                },
            },
        },
    ]


def test_component_classes_never_called_and_exact_pricing(tmp_path):
    _write_jsonl(tmp_path / "secret_canary_claude.jsonl", _claude_session_rows())
    _write_jsonl(tmp_path / "secret_canary_codex.jsonl", _codex_session_rows())

    report, paths = opc.analyze_prefix_carry(tmp_path)
    assert len(paths) == 2
    assert report["corpus"]["sessions"] == 2
    assert report["corpus"]["sessions_by_runtime"] == {"claude": 1, "codex": 1}

    # Check Claude session (ordinal 1, sorted filename order)
    s1 = report["per_session"][0]
    assert s1["runtime"] == "claude"
    assert s1["requests_with_usage"] == 3
    for cls in opc.PREFIX_CLASSES:
        if cls != "builtin_deferred_menu":
            assert s1["component_tokens"][cls] > 0, f"missing tokens for {cls}"

    # Built-in never-called tools: WebFetch was never called, Read was called.
    # InternalSecretLauncher is non-allowlisted so counted privately, never named!
    assert s1["never_called_builtin_tools"] == ["WebFetch"]
    assert s1["custom_non_mcp_never_called_count"] == 1

    # MCP counts: 3 servers loaded (secret_acme_corp, dormant_crm, active_tracker),
    # 1 called (active_tracker), 2 never called.
    assert s1["mcp_servers_loaded"] == 3
    assert s1["mcp_servers_called"] == 1
    assert s1["mcp_servers_never_called"] == 2
    assert s1["mcp_tools_loaded"] == 5
    assert s1["mcp_tools_called"] == 1
    assert s1["mcp_tools_never_called"] == 4

    # Skills & agents: 2 loaded, 1 called, 1 never called each.
    assert s1["skills_loaded"] == 2
    assert s1["skills_called"] == 1
    assert s1["skills_never_called"] == 1
    assert s1["agents_loaded"] == 2
    assert s1["agents_called"] == 1
    assert s1["agents_never_called"] == 1

    # Independent pricing oracle check for Claude session:
    # Request 1 = 1h cache write -> 2.0x; Request 2 = cache read -> 0.1x; Request 3 = cache read -> 0.1x.
    # Total multiplier across the 3 requests = 2.0 + 0.1 + 0.1 = 2.2x!
    expected_pfx_units = round(s1["prefix_tokens_final"] * 2.2, 2)
    assert s1["prefix_carry_units"] == pytest.approx(expected_pfx_units, abs=0.05)

    # Eager MCP deferral savings for secret_acme_corp (only unused eager MCP tool):
    # (eager_tok - DEFERRED_MENU_TOKENS_PER_TOOL) * 2.2
    assert s1["eager_mcp_deferral_units"] > 0
    assert s1["actionable_unused_units"] > s1["eager_mcp_deferral_units"]
    assert s1["unused_prefix_carry_units"] > s1["actionable_unused_units"]

    # Check Codex session (ordinal 2): exec_command called, apply_patch never called.
    s2 = report["per_session"][1]
    assert s2["runtime"] == "codex"
    assert s2["never_called_builtin_tools"] == ["apply_patch"]

    # Corpus totals equal sum of per-session carry units (R2 conservation).
    assert report["prefix_summary"]["total_prefix_carry_units"] == pytest.approx(
        s1["prefix_carry_units"] + s2["prefix_carry_units"], abs=0.05
    )
    assert report["unused_summary"]["unused_carry_units"] == pytest.approx(
        s1["unused_prefix_carry_units"] + s2["unused_prefix_carry_units"], abs=0.05
    )
    assert report["unused_summary"]["actionable_unused_carry_units"] == pytest.approx(
        s1["actionable_unused_units"] + s2["actionable_unused_units"], abs=0.05
    )


def test_privacy_self_check_passes_and_known_bad_leaks_fail(tmp_path):
    _write_jsonl(tmp_path / "secret_canary_claude.jsonl", _claude_session_rows())
    report, paths = opc.analyze_prefix_carry(tmp_path)

    rendered_txt = opc.format_prefix_carry_report(report)
    rendered_json = json.dumps(report, indent=2, sort_keys=True) + "\n"

    # Must pass strict allowlist + short canary checks on BOTH text and JSON.
    canaries = [
        "secret_acme_corp", "payroll_export", "dormant_crm", "active_tracker",
        "super-secret-unused-skill", "secret-unused-agent", "InternalSecretLauncher",
        "secret_canary_claude",
    ]
    fmt.privacy_self_check(rendered_txt, report, paths, allowed_strings=opc.ALLOWED_REPORT_STRINGS, check_short=True, extra_canaries=canaries)
    fmt.privacy_self_check(rendered_json, report, paths, allowed_strings=opc.ALLOWED_REPORT_STRINGS, check_short=True, extra_canaries=canaries)
    for secret in canaries:
        assert secret.casefold() not in rendered_txt.casefold()
        assert secret.casefold() not in rendered_json.casefold()

    # KNOWN-BAD CONTROL 1: leaking a private MCP server name fails allowlist + canary check.
    leaked_report = json.loads(json.dumps(report))
    leaked_report["never_called_summary"]["top_unused_mcp_servers_anon"][0]["leaked_name"] = "secret_acme_corp"
    with pytest.raises(fmt.PrivacyCheckError):
        fmt.privacy_self_check(
            json.dumps(leaked_report),
            leaked_report,
            paths,
            allowed_strings=opc.ALLOWED_REPORT_STRINGS,
            check_short=True,
            extra_canaries=canaries,
        )

    # KNOWN-BAD CONTROL 2: a path separator in rendered output fails privacy check.
    with pytest.raises(fmt.PrivacyCheckError):
        fmt.privacy_self_check(
            rendered_txt + "leak: /private/secret/CLAUDE.md\n",
            report,
            paths,
            allowed_strings=opc.ALLOWED_REPORT_STRINGS,
            check_short=True,
        )


def test_isolated_python39_cli_text_and_json(tmp_path):
    _write_jsonl(tmp_path / "s1.jsonl", _claude_session_rows())
    py = "/usr/bin/python3" if os.path.exists("/usr/bin/python3") else sys.executable

    for extra_args in ([], ["--json"]):
        proc = subprocess.run(
            [py, "-I", "-S", "-B", str(SCRIPTS / "oracle_prefix_carry.py"), str(tmp_path), *extra_args],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert proc.returncode == 0, f"stderr={proc.stderr!r}"
        assert "/" not in proc.stdout and "\\" not in proc.stdout
        if "--json" in extra_args:
            data = json.loads(proc.stdout)
            assert data["privacy_self_check"] == "passed"
            assert data["corpus"]["sessions"] == 1
        else:
            assert "Prefix Carry Oracle (aggregates only)" in proc.stdout
            assert "Privacy self-check: passed" in proc.stdout


def test_tool_search_lookup_counts_server_as_used(tmp_path):
    """A server looked up via ToolSearch counts as used (never recommended for removal)."""
    rows = _claude_session_rows()
    # Add a ToolSearch call + tool_result referencing dormant_crm
    rows.insert(
        9,
        {
            "type": "assistant",
            "requestId": "req-ts",
            "timestamp": "2026-12-20T10:00:05Z",
            "message": {
                "id": "msg-ts",
                "model": "claude-sonnet-4-20250514",
                "content": [
                    {"type": "tool_use", "id": "ts1", "name": "ToolSearch", "input": {"query": "crm"}},
                ],
                "usage": {
                    "input_tokens": 10,
                    "cache_read_input_tokens": 10200,
                    "cache_creation_input_tokens": 0,
                    "output_tokens": 20,
                },
            },
        },
    )
    rows.insert(
        10,
        {
            "type": "user",
            "timestamp": "2026-12-20T10:00:05Z",
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "ts1",
                        "content": [{"type": "tool_reference", "tool_name": "mcp__dormant_crm__search_leads"}],
                    }
                ],
            },
        },
    )
    _write_jsonl(tmp_path / "ts_session.jsonl", rows)
    report, _ = opc.analyze_prefix_carry(tmp_path)
    s1 = report["per_session"][0]
    assert s1["mcp_servers_called"] == 2
    assert s1["mcp_servers_never_called"] == 1


def test_dynamic_delta_add_remove_and_namespaced_skill_slash_invocation(tmp_path):
    """Mid-session MCP additions only charge later requests; removed tools stop charging; slash invokes skill."""
    rows = [
        {
            "type": "attachment",
            "timestamp": "2026-12-20T12:00:00Z",
            "attachment": {
                "type": "skill_listing",
                "isInitial": True,
                "content": "- acme:deploy-tool: Deploy service\n- acme:idle-tool: Never invoked skill",
            },
        },
        {
            "type": "user",
            "timestamp": "2026-12-20T12:00:01Z",
            "message": {"role": "user", "content": "<command-name>/acme:deploy-tool</command-name>"},
        },
        # Req 1: only skill listing present (1h write = 2.0x)
        {
            "type": "assistant",
            "requestId": "r1",
            "timestamp": "2026-12-20T12:00:02Z",
            "message": {
                "id": "m1",
                "model": "claude-sonnet-4-20250514",
                "content": [{"type": "text", "text": "ok"}],
                "usage": {
                    "input_tokens": 100,
                    "cache_read_input_tokens": 0,
                    "cache_creation_input_tokens": 2000,
                    "cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 2000},
                    "output_tokens": 20,
                },
            },
        },
        # Mid-session MCP menu added before Req 2
        {
            "type": "attachment",
            "timestamp": "2026-12-20T12:00:03Z",
            "attachment": {
                "type": "deferred_tools_delta",
                "addedLines": ["mcp__late_srv__ping Ping late server endpoint"],
                "removedNames": [],
            },
        },
        # Req 2: warm cache read (0.1x)
        {
            "type": "assistant",
            "requestId": "r2",
            "timestamp": "2026-12-20T12:00:04Z",
            "message": {
                "id": "m2",
                "model": "claude-sonnet-4-20250514",
                "content": [{"type": "text", "text": "ok2"}],
                "usage": {
                    "input_tokens": 10,
                    "cache_read_input_tokens": 2100,
                    "cache_creation_input_tokens": 0,
                    "output_tokens": 20,
                },
            },
        },
        # MCP menu removed before Req 3
        {
            "type": "attachment",
            "timestamp": "2026-12-20T12:00:05Z",
            "attachment": {
                "type": "deferred_tools_delta",
                "addedLines": [],
                "removedNames": ["mcp__late_srv__ping"],
            },
        },
        # Req 3: cold cache rebuild (5m write = 1.25x, cache_read=0)
        {
            "type": "assistant",
            "requestId": "r3",
            "timestamp": "2026-12-20T12:00:06Z",
            "message": {
                "id": "m3",
                "model": "claude-sonnet-4-20250514",
                "content": [{"type": "text", "text": "ok3"}],
                "usage": {
                    "input_tokens": 10,
                    "cache_read_input_tokens": 0,
                    "cache_creation_input_tokens": 2100,
                    "cache_creation": {"ephemeral_5m_input_tokens": 2100, "ephemeral_1h_input_tokens": 0},
                    "output_tokens": 20,
                },
            },
        },
    ]
    _write_jsonl(tmp_path / "dyn.jsonl", rows)
    report, _ = opc.analyze_prefix_carry(tmp_path)
    s = report["per_session"][0]
    assert s["skills_loaded"] == 2
    assert s["skills_called"] == 1
    assert s["skills_never_called"] == 1
    # late_srv only present on Req 2 (0.1x), NOT Req 1 (2.0x) and NOT Req 3 (1.25x).
    menu_units = s["component_carry_units"]["mcp_deferred_menu"]
    menu_tok_req2 = report["by_component_class"]["mcp_deferred_menu"]["carried_tokens"]
    assert menu_tok_req2 > 0
    assert menu_units == pytest.approx(round(menu_tok_req2 * 0.1, 2), abs=0.05)
    # Skill listing present on all 3 reqs: 2.0 + 0.1 + 1.25 = 3.35x
    skill_tok = s["component_tokens"]["skill_listing"]
    assert s["component_carry_units"]["skill_listing"] == pytest.approx(round(skill_tok * 3.35, 2), abs=0.05)

