"""Synthetic fixture tests and known-bad controls for scripts/oracle_result_carry.py."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

import pytest

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from scripts import bench_replay as replay
from scripts import oracle_result_carry as orc
from scripts import oracle_workload_format as fmt


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")


def _claude_turn(
    req_id: str,
    tool_use_id: str,
    tool_name: str,
    tool_input: dict,
    tool_result: str,
    *,
    cache_read: int = 50000,
    cache_write_1h: int = 2000,
    input_tokens: int = 50,
    output_tokens: int = 120,
    model: str = "claude-sonnet-4-6",
) -> list[dict]:
    return [
        {
            "type": "assistant",
            "requestId": req_id,
            "message": {
                "id": req_id,
                "model": model,
                "content": [
                    {"type": "tool_use", "id": tool_use_id, "name": tool_name, "input": tool_input}
                ],
                "usage": {
                    "input_tokens": input_tokens,
                    "cache_read_input_tokens": cache_read,
                    "cache_creation_input_tokens": cache_write_1h,
                    "cache_creation": {"ephemeral_1h_input_tokens": cache_write_1h, "ephemeral_5m_input_tokens": 0},
                    "output_tokens": output_tokens,
                },
            },
        },
        {
            "type": "user",
            "message": {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": tool_use_id, "content": tool_result}],
            },
        },
    ]


def _final_assistant(req_id: str, *, cache_read: int = 60000, model: str = "claude-sonnet-4-6") -> dict:
    return {
        "type": "assistant",
        "requestId": req_id,
        "message": {
            "id": req_id,
            "model": model,
            "content": [{"type": "text", "text": "Done."}],
            "usage": {
                "input_tokens": 20,
                "cache_read_input_tokens": cache_read,
                "cache_creation_input_tokens": 0,
                "output_tokens": 40,
            },
        },
    }


def test_all_eight_shape_classes_and_single_owner_accounting(tmp_path):
    file_body = "\n".join(
        f"     {i}\tdef compute_worker_value_{i:03d}(alpha, beta): return alpha * {i} + beta"
        for i in range(1, 55)
    )
    # Second read overlaps lines 1-45 unchanged and modifies lines 46-54.
    file_body_v2 = "\n".join(
        [
            f"     {i}\tdef compute_worker_value_{i:03d}(alpha, beta): return alpha * {i} + beta"
            for i in range(1, 46)
        ]
        + [
            f"     {i}\tdef compute_worker_value_{i:03d}(alpha, beta): return (alpha + 1) * {i} + beta"
            for i in range(46, 55)
        ]
    )

    search_body = "\n".join(
        f"packages/core/services/billing/calculator_engine.py:{100 + i}:    total += compute_rate_{i:03d}(ctx)"
        for i in range(1, 41)
    )

    tb_block = (
        '  File "packages/core/worker.py", line 42, in run_job\n'
        '    return execute_stage(payload)\n'
        '  File "packages/core/stage.py", line 88, in execute_stage\n'
        '    raise ValueError("bad stage")\n'
    )
    test_log_body = (
        "============================= test session starts ==============================\n"
        + "\n".join(f"tests/test_suite_{i // 10}.py::test_case_{i:03d} PASSED" for i in range(1, 61))
        + "\n"
        + "tests/test_suite_fail.py::test_broken FAILED\n"
        + "Traceback (most recent call last):\n"
        + tb_block
        + "ValueError: bad stage\n"
        + "During handling of the above exception, another exception occurred:\n"
        + "Traceback (most recent call last):\n"
        + tb_block
        + "ValueError: bad stage\n"
        + "1 failed, 60 passed in 1.23s\n"
    )

    build_log_body = (
        "   Compiling serde v1.0.210\n"
        + "\n".join(f"   Compiling crate_dep_{i:02d} v0.{i}.0" for i in range(1, 35))
        + "\n"
        + "[====>    ] 25%\r[=======> ] 75%\r[=========] 100% done\n"
        + "    Finished `dev` profile [unoptimized + debuginfo] target(s) in 4.12s\n"
    )

    json_body = json.dumps([{"id": i, "status": "ok", "value": i * 10} for i in range(40)], indent=2)
    diff_body = (
        "diff --git a/src/app.py b/src/app.py\n"
        "index 1111111..2222222 100644\n"
        "--- a/src/app.py\n"
        "+++ b/src/app.py\n"
        "@@ -1,4 +1,4 @@\n"
        " def main():\n"
        "-    return 1\n"
        "+    return 2\n"
    )
    listing_body = "\n".join(f"src/module_{i:02d}/handler.py" for i in range(1, 35))
    other_body = "Service health summary:\n" + ("heartbeat ok status=green\n" * 20)

    rows: list[dict] = [{"type": "user", "cwd": "/repo", "message": {"role": "user", "content": "Inspect all shapes."}}]
    calls = [
        ("Bash", {"command": "sed -n '1,54p' src/worker.py"}, file_body),
        ("Bash", {"command": "sed -n '1,54p' src/worker.py"}, file_body_v2),
        ("Bash", {"command": "rg -n compute_rate packages/"}, search_body),
        ("Bash", {"command": "pytest -v tests/"}, test_log_body),
        ("Bash", {"command": "cargo build"}, build_log_body),
        ("Bash", {"command": "jq . data.json"}, json_body),
        ("Bash", {"command": "git diff src/app.py"}, diff_body),
        ("Bash", {"command": "find src -type f"}, listing_body),
        ("Bash", {"command": "echo status"}, other_body),
    ]
    for idx, (tname, tinp, tres) in enumerate(calls, 1):
        rows.extend(_claude_turn(f"r{idx}", f"tu_{idx}", tname, tinp, tres, cache_read=50000 + idx * 1000))
    # Add 5 trailing requests so every result rides >= 5 later requests.
    for extra in range(1, 6):
        rows.append(_final_assistant(f"r_tail_{extra}", cache_read=70000 + extra * 500))

    _write_jsonl(tmp_path / "all_shapes.jsonl", rows)
    report, paths = orc.analyze_result_carry(tmp_path)

    # Every one of the 8 shapes must be populated.
    for shape in orc.SHAPE_CLASSES:
        assert report["by_shape"][shape]["calls"] >= 1, f"missing shape {shape}"

    # Verify exact single-owner accounting: sum(mechanism tokens) == gross_removable_tokens.
    rs = report["removable_summary"]
    mech_tok_sum = sum(rs["by_mechanism"][m]["tokens"] for m in orc.REMOVABLE_MECHANISMS)
    assert mech_tok_sum == rs["gross_removable_tokens"]

    # Every key mechanism fired on its targeted fixture.
    assert rs["by_mechanism"]["unchanged_file_regions"]["tokens"] > 200
    assert rs["by_mechanism"]["passing_test_noise"]["tokens"] > 200
    assert rs["by_mechanism"]["progress_bars"]["tokens"] > 100
    assert rs["by_mechanism"]["repeated_stack_frames"]["tokens"] > 20
    assert rs["by_mechanism"]["repeated_search_prefixes"]["tokens"] > 50
    assert rs["by_mechanism"]["duplicate_context_blocks"]["tokens"] > 20

    # Top-10 tables populated and sorted monotonically descending.
    top_carry = report["top_10_by_carry_units"]
    assert 1 <= len(top_carry) <= 10
    assert [r["carry_units"] for r in top_carry] == sorted([r["carry_units"] for r in top_carry], reverse=True)

    top_rem = report["top_10_by_removable_units"]
    assert [r["removable_carry_units_net"] for r in top_rem] == sorted(
        [r["removable_carry_units_net"] for r in top_rem], reverse=True
    )

    # Privacy self-check passes strictly on both text and JSON renderings.
    text_out = orc.format_result_carry_report(report)
    fmt.privacy_self_check(text_out, report, paths, allowed_strings=orc.ALLOWED_REPORT_STRINGS, check_short=True)
    json_out = json.dumps(report, indent=2)
    fmt.privacy_self_check(json_out, report, paths, allowed_strings=orc.ALLOWED_REPORT_STRINGS, check_short=True)


def test_persistence_carry_stops_at_compaction_and_resets_seen_context(tmp_path):
    """Known-bad control: carry MUST stop at compact_boundary and post-compaction
    re-reads MUST NOT be counted as unchanged_file_regions already in context."""
    body = "\n".join(
        f"    {i}\tconst item_{i:03d} = process_record_payload({i}, config_map);"
        for i in range(1, 51)
    )
    tok = replay.estimate(body)

    rows: list[dict] = [{"type": "user", "cwd": "/repo", "message": {"role": "user", "content": "Go."}}]
    # Call 1 arrives before r2 -> rides r2, r3 (2 later requests in epoch 0).
    rows.extend(_claude_turn("r1", "tu_1", "Bash", {"command": "sed -n '1,50p' src/a.ts"}, body, cache_read=10000, cache_write_1h=0))
    rows.append(_final_assistant("r2", cache_read=12000))
    rows.append(_final_assistant("r3", cache_read=12000))
    # Full compaction boundary resets epoch 0 -> epoch 1.
    rows.append({"type": "system", "subtype": "compact_boundary", "uuid": "cb1", "compactMetadata": {"trigger": "auto"}})
    rows.append({"type": "user", "isCompactSummary": True, "message": {"role": "user", "content": "Summary."}})
    # Call 2 reads exact same body AFTER compaction -> rides 10 later requests in epoch 1,
    # and MUST have 0 unchanged_file_regions because epoch 0 was compacted away!
    rows.extend(_claude_turn("r4", "tu_2", "Bash", {"command": "sed -n '1,50p' src/a.ts"}, body, cache_read=5000, cache_write_1h=0))
    for k in range(5, 15):
        rows.append(_final_assistant(f"r{k}", cache_read=8000))

    _write_jsonl(tmp_path / "compaction_carry.jsonl", rows)
    report, _ = orc.analyze_result_carry(tmp_path)

    fr = report["by_shape"]["file_read"]
    assert fr["calls"] == 2
    assert fr["arrival_tokens"] == 2 * tok
    # Call 1 rides 1 later request (r3 after arriving at r2); Call 2 rides 9 later requests (r6..r14 after arriving at r5).
    # Total carry_tokens = tok * (1 + 9) = 10 * tok.
    assert fr["carry_tokens"] == 10 * tok
    assert fr["max_later_requests"] == 9
    # Post-compaction re-read must NOT be treated as still-in-context duplicate!
    assert fr["removable_tokens_gross"] == 0
    assert fr["removable_tokens_net"] == 0


def test_pointer_overhead_prevents_small_result_inflation(tmp_path):
    """Falsifier: tiny results with < POINTER_OVERHEAD_TOKENS removable tokens yield 0 net removable."""
    small_test = (
        "tests/t.py::test_a PASSED\n"
        "tests/t.py::test_b PASSED\n"
        "tests/t.py::test_c PASSED\n"
        "3 passed in 0.01s\n"
    )
    rows = [{"type": "user", "cwd": "/repo", "message": {"role": "user", "content": "Run tiny test."}}]
    rows.extend(_claude_turn("r1", "tu_1", "Bash", {"command": "pytest tests/t.py"}, small_test))
    rows.append(_final_assistant("r2"))
    rows.append(_final_assistant("r3"))

    _write_jsonl(tmp_path / "tiny_test.jsonl", rows)
    report, _ = orc.analyze_result_carry(tmp_path)
    tl = report["by_shape"]["test_log"]
    assert tl["removable_tokens_gross"] > 0
    assert tl["removable_tokens_gross"] < orc.POINTER_OVERHEAD_TOKENS
    assert tl["removable_tokens_net"] == 0
    assert tl["removable_calls"] == 0


def test_privacy_known_bad_control_catches_leaks_and_canaries(tmp_path):
    """Known-bad control: transcript secret canary never leaks, and injecting one fails privacy_self_check."""
    canary = "SUPERSECRET_CANARY_TOKEN_991827"
    secret_path = "/Users/alice/private_repo/secret_file_xyz.py"
    body = "\n".join(f"{secret_path}:{i}:    val = '{canary}_{i}'" for i in range(1, 25))
    rows = [{"type": "user", "cwd": "/Users/alice/private_repo", "message": {"role": "user", "content": "Search."}}]
    rows.extend(_claude_turn("r1", "tu_1", "Bash", {"command": f"rg {canary} {secret_path}"}, body))
    rows.append(_final_assistant("r2"))

    _write_jsonl(tmp_path / "canary_session_7711.jsonl", rows)
    report, paths = orc.analyze_result_carry(tmp_path)
    rendered = orc.format_result_carry_report(report)

    assert canary not in rendered
    assert "secret_file_xyz" not in rendered
    assert "canary_session_7711" not in rendered
    assert "/" not in rendered
    fmt.privacy_self_check(
        rendered, report, paths,
        allowed_strings=orc.ALLOWED_REPORT_STRINGS,
        check_short=True,
        extra_canaries=[canary, "secret_file_xyz"],
    )

    # Known-bad control: leaking a canary or non-allowlisted string MUST raise PrivacyCheckError.
    bad_report = dict(report, privacy_self_check="leaked_value_not_allowed")
    with pytest.raises(fmt.PrivacyCheckError):
        fmt.privacy_self_check(rendered, bad_report, paths, allowed_strings=orc.ALLOWED_REPORT_STRINGS, check_short=True)

    with pytest.raises(fmt.PrivacyCheckError):
        fmt.privacy_self_check(
            rendered + "\n" + canary, report, paths,
            allowed_strings=orc.ALLOWED_REPORT_STRINGS,
            check_short=True,
            extra_canaries=[canary],
        )


def test_cli_runs_under_isolated_python39_and_json_mode(tmp_path):
    body = "\n".join(f"src/mod.py:{i}:    line_payload_{i} = {i}" for i in range(1, 30))
    rows = [{"type": "user", "cwd": "/repo", "message": {"role": "user", "content": "Grep."}}]
    rows.extend(_claude_turn("r1", "tu_1", "Bash", {"command": "rg line_payload src/"}, body))
    rows.append(_final_assistant("r2"))
    rows.append(_final_assistant("r3"))
    _write_jsonl(tmp_path / "cli_fixture.jsonl", rows)

    py_bin = "/usr/bin/python3" if Path("/usr/bin/python3").is_file() else sys.executable
    for extra_args in ([], ["--json", "--top", "5"]):
        proc = subprocess.run(
            [py_bin, "-I", "-S", "-B", str(REPO / "scripts" / "oracle_result_carry.py"), str(tmp_path), *extra_args],
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert proc.returncode == 0, f"stderr={proc.stderr}"
        assert "/" not in proc.stdout
        if "--json" in extra_args:
            data = json.loads(proc.stdout)
            assert data["aggregates_only"] is True
            assert data["privacy_self_check"] == "passed"
            assert data["corpus"]["total_calls"] == 1
        else:
            assert "Tool Result Carry Oracle (aggregates only)" in proc.stdout
            assert "Privacy self-check: passed" in proc.stdout


def test_codex_wrapper_and_persistence_pricing(tmp_path):
    """Codex exec_command outputs wrapped with Chunk ID / Exit code / Output: classify cleanly."""
    body = "Chunk ID: c1\nWall time: 0.1s\nProcess exited with code 0\nOutput:\n" + "\n".join(
        f"crates/core/src/engine.rs:{i}:    pub fn handle_step_{i:02d}(state: &mut State) -> Result<()>"
        for i in range(1, 35)
    )
    rows = [
        {"type": "session_meta", "payload": {"cwd": "/repo", "model": "gpt-5.3-codex"}},
        {
            "type": "response_item",
            "payload": {
                "type": "function_call",
                "call_id": "call_1",
                "name": "exec_command",
                "arguments": json.dumps({"cmd": "rg -n handle_step crates/"}),
            },
        },
        {"type": "response_item", "payload": {"type": "function_call_output", "call_id": "call_1", "output": body}},
        {
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "info": {
                    "total_token_usage": {"input_tokens": 5000, "cached_input_tokens": 2000, "output_tokens": 100},
                    "last_token_usage": {"input_tokens": 5000, "cached_input_tokens": 2000, "output_tokens": 100},
                },
            },
        },
        {
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "info": {
                    "total_token_usage": {"input_tokens": 10200, "cached_input_tokens": 6800, "output_tokens": 200},
                    "last_token_usage": {"input_tokens": 5200, "cached_input_tokens": 4800, "output_tokens": 100},
                },
            },
        },
    ]
    _write_jsonl(tmp_path / "codex_carry.jsonl", rows)
    report, paths = orc.analyze_result_carry(tmp_path)
    assert report["corpus"]["sessions_by_runtime"] == {"codex": 1}
    assert report["by_shape"]["search"]["calls"] == 1
    assert report["by_shape"]["search"]["max_later_requests"] == 1
    fmt.privacy_self_check(
        orc.format_result_carry_report(report),
        report,
        paths,
        allowed_strings=orc.ALLOWED_REPORT_STRINGS,
        check_short=True,
    )
