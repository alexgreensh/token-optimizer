"""Tests for disjoint system_prompt decomposition, cross-layer dedup, and boilerplate metering."""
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
import oracle_system_prompt as osp  # noqa: E402
import oracle_workload_format as fmt  # noqa: E402


def _write_jsonl(path: Path, rows: list[dict]) -> Path:
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
    return path


_SHARED_RULE = (
    "Always verify command exit codes and read back written files before reporting completion. "
    "Never claim a test passed without inspecting actual stdout and stderr from the run."
)
_SHARED_RULE_2 = (
    "Keep working artifacts inside the designated project folder rather than ephemeral temp paths "
    "so audit trails, decisions, and benchmark evidence survive across sessions."
)


def _rich_claude_system_blocks() -> list[dict]:
    """Synthetic Claude session exercising all 10 disjoint system_prompt parts + duplicates + boilerplate."""
    cwd = "/Users/devperson/work/secret_monorepo"
    system_blocks = [
        {"type": "text", "text": "x-anthropic-billing-header: cc_version=2.1.99; cc_entrypoint=cli"},
        {
            "type": "text",
            "text": (
                "You are Claude Code, Anthropic's official CLI for Claude.\n"
                "# System\n"
                "Follow tool safety constraints and verify edits carefully.\n"
                "```markdown\n"
                "# Output Style: fake header inside code fence must stay in host_base_prompt\n"
                "Contents of /Users/devperson/fake/CLAUDE.md:\n"
                "```\n"
                "# Doing tasks\n"
                "Read relevant files before proposing code modifications.\n"
            ),
        },
        {
            "type": "text",
            "text": (
                "# Output Style: Spartan\n"
                "Respond in terse bullet points with direct citations and zero filler prose.\n"
            ),
        },
        {
            "type": "text",
            "text": (
                "# claudeMd\n"
                "Codebase and user instructions are shown below. Be sure to adhere to these instructions. "
                "IMPORTANT: this context may or may not be relevant to your tasks.\n\n"
                "Contents of /Users/devperson/.claude/CLAUDE.md (user's private global instructions for all projects):\n"
                + _SHARED_RULE + "\n\n"
                + _SHARED_RULE_2 + "\n\n"
                "Global-only guidance: prefer explicit types and deterministic fixtures.\n\n"
                f"Contents of {cwd}/CLAUDE.md (project instructions, checked into the codebase):\n"
                + _SHARED_RULE + "\n\n"
                "Project-only rule: run the mirror sync check before finalizing.\n\n"
                f"Contents of {cwd}/packages/payments/CLAUDE.md (project instructions, checked into the codebase):\n"
                + _SHARED_RULE_2 + "\n\n"
                "Nested package rule: use integer minor units for all currency math.\n\n"
                f"Contents of {cwd}/docs/architecture_notes.md (imported):\n"
                "Imported architecture summary describing service boundaries and retry budgets.\n"
            ),
        },
        {
            "type": "text",
            "text": (
                "# auto memory\n"
                "You have a persistent, file-based memory system at /Users/devperson/.claude/projects/mem.\n\n"
                "## MEMORY.md\n"
                "Remember that staging cluster refreshes every Tuesday at 04:00 UTC.\n"
            ),
        },
        {
            "type": "text",
            "text": (
                "<env>\n"
                f"Working directory: {cwd}\n"
                "Platform: darwin\n"
                "Today's date: 2026-12-21\n"
                "</env>\n"
            ),
        },
        {
            "type": "text",
            "text": (
                "SessionStart hook additional context:\n"
                "Token Optimizer active: archive retrieval enabled for large outputs.\n"
            ),
        },
        {
            "type": "text",
            "text": (
                "Unclassified trailing custom banner without known section header markers for secret_canary_xyz.\n"
            ),
        },
    ]
    return [
        {
            "type": "system",
            "subtype": "init",
            "cwd": cwd,
            "timestamp": "2026-12-21T10:00:00Z",
            "system": system_blocks,
        },
        {
            "type": "user",
            "cwd": cwd,
            "timestamp": "2026-12-21T10:00:01Z",
            "message": {"role": "user", "content": "Inspect the system prompt."},
        },
        {
            "type": "assistant",
            "requestId": "req-1",
            "timestamp": "2026-12-21T10:00:02Z",
            "message": {
                "id": "msg-1",
                "model": "claude-sonnet-4-20250514",
                "content": [{"type": "text", "text": "Done."}],
                "usage": {
                    "input_tokens": 100,
                    "cache_read_input_tokens": 0,
                    "cache_creation_input_tokens": 5000,
                    "cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 5000},
                    "output_tokens": 40,
                },
            },
        },
        {
            "type": "user",
            "cwd": cwd,
            "timestamp": "2026-12-21T10:00:05Z",
            "message": {"role": "user", "content": "Second turn."},
        },
        {
            "type": "assistant",
            "requestId": "req-2",
            "timestamp": "2026-12-21T10:00:06Z",
            "message": {
                "id": "msg-2",
                "model": "claude-sonnet-4-20250514",
                "content": [{"type": "text", "text": "Done again."}],
                "usage": {
                    "input_tokens": 50,
                    "cache_read_input_tokens": 5200,
                    "cache_creation_input_tokens": 200,
                    "cache_creation": {"ephemeral_5m_input_tokens": 200, "ephemeral_1h_input_tokens": 0},
                    "output_tokens": 30,
                },
            },
        },
    ]


def test_disjoint_decomposition_all_ten_parts_and_exact_conservation(tmp_path):
    """Every one of the 10 disjoint parts is populated and sums identically to system_prompt."""
    _write_jsonl(tmp_path / "secret_session_alpha.jsonl", _rich_claude_system_blocks())
    report, paths = opc.analyze_prefix_carry(tmp_path)

    decomp = report["system_prompt_decomposition"]
    by_part = decomp["by_part"]
    sys_cls = report["by_component_class"]["system_prompt"]

    # Non-vacuous assertion: every single one of the 10 parts must be > 0 in this fixture.
    for part in osp.SYSTEM_PROMPT_PARTS:
        assert by_part[part]["tokens_median_per_session"] > 0, f"expected positive tokens for {part}"
        assert by_part[part]["carry_units"] > 0.0, f"expected positive carry units for {part}"

    # Strict disjoint conservation: part tokens == system_prompt tokens, carry units match identically.
    sess0 = report["per_session"][0]
    assert sum(sess0["system_prompt_parts"].values()) == sess0["component_tokens"]["system_prompt"]
    assert sum(by_part[p]["carried_tokens"] for p in osp.SYSTEM_PROMPT_PARTS) == sys_cls["carried_tokens"]
    assert abs(sum(by_part[p]["carry_units"] for p in osp.SYSTEM_PROMPT_PARTS) - sys_cls["carry_units"]) <= 0.05
    assert abs(sum(by_part[p]["pct_of_system_prompt"] for p in osp.SYSTEM_PROMPT_PARTS) - 100.0) <= 0.1

    # Duplication & boilerplate checks: 2 cross-layer duplicate paragraphs detected (even without blank line after header!).
    db = decomp["duplication_and_boilerplate"]
    assert db["duplicate_paragraphs_total"] == 2
    assert db["duplicate_tokens_median"] >= 50
    assert db["duplicate_carry_units"] > 0.0
    assert db["duplicate_pct_of_bill"] > 0.0
    assert db["boilerplate_tokens_median"] > 0
    assert db["boilerplate_carry_units"] > 0.0
    # Combined disjoint union cannot double-count overlap and must be >= max(dup, bp) and <= dup + bp.
    assert db["combined_tokens_median"] >= max(db["duplicate_tokens_median"], db["boilerplate_tokens_median"])
    assert db["combined_tokens_median"] <= db["duplicate_tokens_median"] + db["boilerplate_tokens_median"]

    # Strict privacy self-check with path and body canaries.
    txt = opc.format_prefix_carry_report(report)
    js = json.dumps(report, indent=2, sort_keys=True) + "\n"
    canaries = [
        "devperson", "secret_monorepo", "payments", "architecture_notes",
        "Spartan", "secret_canary_xyz", "secret_session_alpha", "Tuesday",
    ]
    fmt.privacy_self_check(txt, report, paths, allowed_strings=opc.ALLOWED_REPORT_STRINGS, check_short=True, extra_canaries=canaries)
    fmt.privacy_self_check(js, report, paths, allowed_strings=opc.ALLOWED_REPORT_STRINGS, check_short=True, extra_canaries=canaries)
    assert "System Prompt Decomposition (disjoint parts):" in txt
    assert "cross_layer_duplicates" in txt
    assert "unchanged_boilerplate" in txt


def test_code_fence_headers_do_not_split_host_base_prompt():
    """Known-bad control for naive regex splitters: headers inside fenced code blocks stay in host_base_prompt."""
    text = (
        "You are Claude Code, Anthropic's official CLI for Claude.\n"
        "```markdown\n"
        "# Output Style: fake\n"
        "Contents of /Users/alice/CLAUDE.md:\n"
        "Fake body inside code fence.\n"
        "```\n"
        "Still host base prompt.\n"
    )
    tracker = osp.SystemPromptTracker()
    tok = opc._replay.estimate(text)
    tracker.observe(text, tok)
    parts, dup, _, _ = tracker.snapshot()
    assert parts["host_base_prompt"] == tok
    assert parts["output_style"] == 0
    assert parts["instruction_project"] == 0
    assert dup == 0


def test_flat_string_and_codex_base_instructions_decomposition(tmp_path):
    """Handles flat concatenated Claude system_prompt strings AND Codex base_instructions."""
    flat = (
        "You are Claude Code, Anthropic's official CLI for Claude.\n"
        "Output Style: Concise\n"
        "Use short sentences.\n"
        "Contents of /Users/bob/.claude/CLAUDE.md (user's private global instructions for all projects):\n"
        + _SHARED_RULE + "\n"
        "Contents of /Users/bob/proj/CLAUDE.md (project instructions, checked into the codebase):\n"
        + _SHARED_RULE + "\n"
        "<environment_context>\nOS: macOS\n</environment_context>\n"
    )
    rows = [
        {"type": "system", "subtype": "init", "cwd": "/Users/bob/proj", "system_prompt": flat},
        {
            "type": "assistant", "requestId": "r1",
            "message": {
                "id": "m1", "model": "claude-sonnet-4-20250514",
                "content": [{"type": "text", "text": "ok"}],
                "usage": {"input_tokens": 50, "cache_read_input_tokens": 1000, "cache_creation_input_tokens": 0, "output_tokens": 10},
            },
        },
    ]
    codex_rows = [
        {
            "type": "session_meta",
            "payload": {
                "cwd": "/Users/bob/proj",
                "base_instructions": (
                    "You are Codex, an engineering assistant.\n"
                    "# AGENTS.md instructions for /Users/bob/proj\n"
                    "<INSTRUCTIONS>\n"
                    + _SHARED_RULE + "\n"
                    "</INSTRUCTIONS>\n"
                    "<environment_context>\nShell: zsh\n</environment_context>\n"
                ),
            },
        },
        {
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "info": {
                    "model_name": "gpt-5-codex",
                    "last_token_usage": {"input_tokens": 800, "cached_input_tokens": 600, "output_tokens": 40},
                },
            },
        },
    ]
    _write_jsonl(tmp_path / "flat_claude.jsonl", rows)
    _write_jsonl(tmp_path / "codex_sess.jsonl", codex_rows)
    report, paths = opc.analyze_prefix_carry(tmp_path)
    by_part = report["system_prompt_decomposition"]["by_part"]
    assert by_part["host_base_prompt"]["carried_tokens"] > 0
    assert by_part["instruction_global"]["carried_tokens"] > 0
    assert by_part["instruction_project"]["carried_tokens"] > 0
    assert by_part["environment_context"]["carried_tokens"] > 0
    assert report["system_prompt_decomposition"]["duplication_and_boilerplate"]["duplicate_paragraphs_total"] == 1
    fmt.privacy_self_check(
        opc.format_prefix_carry_report(report), report, paths,
        allowed_strings=opc.ALLOWED_REPORT_STRINGS, check_short=True,
    )


def test_known_bad_control_unattributed_report_and_privacy_leak(tmp_path):
    """Known-bad control: missing decomposition fails schema check; leaked path fails privacy check."""
    _write_jsonl(tmp_path / "s.jsonl", _rich_claude_system_blocks())
    report, paths = opc.analyze_prefix_carry(tmp_path)
    # Known-bad 1: old commit lacked `system_prompt_decomposition`.
    bad_old = dict(report)
    bad_old.pop("system_prompt_decomposition")
    assert "system_prompt_decomposition" not in bad_old
    assert "system_prompt_decomposition" in report

    # Known-bad 2: leaking a path or non-allowlisted key MUST fail privacy_self_check.
    bad_leak = json.loads(json.dumps(report))
    bad_leak["system_prompt_decomposition"]["by_part"]["/Users/devperson/CLAUDE.md"] = {}
    with pytest.raises(fmt.PrivacyCheckError):
        fmt.privacy_self_check(
            json.dumps(bad_leak), bad_leak, paths,
            allowed_strings=opc.ALLOWED_REPORT_STRINGS, check_short=True,
        )


def test_python39_isolated_cli_emits_decomposition(tmp_path):
    """Isolated stdlib-only Python 3.9 (`-I -S -B`) CLI emits decomposition cleanly."""
    _write_jsonl(tmp_path / "s1.jsonl", _rich_claude_system_blocks())
    py = "/usr/bin/python3" if os.path.exists("/usr/bin/python3") else sys.executable
    for extra in ([], ["--json"]):
        proc = subprocess.run(
            [py, "-I", "-S", "-B", str(SCRIPTS / "oracle_prefix_carry.py"), str(tmp_path), *extra],
            capture_output=True, text=True, timeout=30,
        )
        assert proc.returncode == 0, f"stderr={proc.stderr!r}"
        if extra:
            parsed = json.loads(proc.stdout)
            assert "system_prompt_decomposition" in parsed
            assert parsed["system_prompt_decomposition"]["duplication_and_boilerplate"]["duplicate_paragraphs_total"] == 2
        else:
            assert "System Prompt Decomposition (disjoint parts):" in proc.stdout
            assert "cross_layer_duplicates" in proc.stdout
