"""Synthetic fixture tests for scripts/milestone_oracle.py (Section 3 specification).

All fixtures are strictly synthetic. Never opens real transcripts or /private/tmp.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import subprocess
import sys

import pytest

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from scripts import milestone_oracle as mo
from scripts import oracle_workload as ow
from scripts import oracle_workload_format as fmt


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")


def _claude_user(text: str, ts: str) -> dict:
    return {"type": "user", "timestamp": ts, "message": {"role": "user", "content": text}}


def _claude_asst(
    req_id: str,
    text: str,
    ts: str,
    *,
    fresh: int = 1000,
    cr: int = 180_000,
    cw1: int = 0,
    cw5: int = 0,
    out: int = 200,
    tool_uses: list[dict] | None = None,
    branch: str = "main",
) -> dict:
    content: list[dict] = []
    if text:
        content.append({"type": "text", "text": text})
    for tu in tool_uses or []:
        content.append(tu)
    usage: dict = {
        "input_tokens": fresh,
        "cache_read_input_tokens": cr,
        "output_tokens": out,
    }
    if cw1 or cw5:
        usage["cache_creation_input_tokens"] = cw1 + cw5
        usage["cache_creation"] = {"ephemeral_5m_input_tokens": cw5, "ephemeral_1h_input_tokens": cw1}
    return {
        "type": "assistant",
        "timestamp": ts,
        "gitBranch": branch,
        "requestId": req_id,
        "message": {"id": req_id, "model": "claude-sonnet-4-6", "content": content, "usage": usage},
    }


def _claude_tool_result(tool_use_id: str, content: str, ts: str, *, is_error: bool = False) -> dict:
    return {
        "type": "user",
        "timestamp": ts,
        "message": {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": tool_use_id, "content": content, "is_error": is_error}],
        },
    }


def _make_rich_claude_session(path: Path, *, num_followup: int = 35) -> None:
    rows: list[dict] = []
    # Turn 1: initial user prompt + Bash pytest failing
    rows.append(_claude_user("Fix billing ledger and run tests.", "2026-12-20T10:00:00Z"))
    rows.append(_claude_asst(
        "req-1", "", "2026-12-20T10:01:00Z",
        fresh=500, cr=160_000, cw1=5000, out=200,
        tool_uses=[{"type": "tool_use", "id": "tu-1", "name": "Bash", "input": {"command": "pytest tests/test_ledger.py"}}],
    ))
    rows.append(_claude_tool_result("tu-1", "1 failed", "2026-12-20T10:01:05Z", is_error=True))

    # Turn 2: failed check still unresolved -> MUST BE REFUSED (failing_check_mid_fix)
    rows.append(_claude_asst(
        "req-2", "Investigating the failure now.", "2026-12-20T10:02:00Z",
        fresh=500, cr=170_000, cw1=2000, out=300,
    ))

    # Turn 3: rerun pytest -> passes!
    rows.append(_claude_asst(
        "req-3", "", "2026-12-20T10:03:00Z",
        fresh=500, cr=175_000, cw1=1000, out=100,
        tool_uses=[{"type": "tool_use", "id": "tu-2", "name": "Bash", "input": {"command": "pytest tests/test_ledger.py"}}],
    ))
    rows.append(_claude_tool_result("tu-2", "1 passed", "2026-12-20T10:03:05Z", is_error=False))

    # Turn 4: assistant asks a blocking question -> MUST BE REFUSED (unanswered_question)
    rows.append(_claude_asst(
        "req-4", "Should we enable strict mode?", "2026-12-20T10:04:00Z",
        fresh=500, cr=180_000, cw1=1000, out=100,
    ))

    # Turn 5: user answers, assistant finishes cleanly -> SAFE ELIGIBLE MILESTONE at 150K & 200K!
    rows.append(_claude_user("Yes, keep strict mode enabled.", "2026-12-20T10:05:00Z"))
    rows.append(_claude_asst(
        "req-5", "Strict mode enabled and all tests pass. Milestone complete.", "2026-12-20T10:05:10Z",
        fresh=500, cr=205_000, cw1=1000, out=150,
    ))

    # Follow-up turns (num_followup > 10 to prove NO 10-call cap!)
    for i in range(num_followup):
        tid = f"tu-f-{i}"
        rows.append(_claude_asst(
            f"req-f-{i}", "", f"2026-12-20T10:{10 + (i // 60):02d}:{i % 60:02d}Z",
            fresh=200, cr=210_000 + i * 500, cw1=500, out=100,
            tool_uses=[{"type": "tool_use", "id": tid, "name": "Read", "input": {"file_path": "/repo/a.py"}}],
        ))
        rows.append(_claude_tool_result(tid, "1\tpass\n", f"2026-12-20T10:{10 + (i // 60):02d}:{i % 60:02d}Z"))

    # Real full compaction boundary -> resets cumulative reduction!
    rows.append({
        "type": "system",
        "subtype": "compact_boundary",
        "timestamp": "2026-12-20T11:00:00Z",
        "uuid": "cb-1",
        "compactMetadata": {"trigger": "auto", "preTokens": 230_000, "postTokens": 55_000},
    })
    rows.append({
        "type": "user",
        "isCompactSummary": True,
        "timestamp": "2026-12-20T11:00:01Z",
        "message": {"role": "user", "content": "Compact summary text."},
    })
    # Post-compaction turns in epoch 1 (must NOT be credited to epoch 0 boundary)
    for j in range(5):
        rows.append(_claude_asst(
            f"req-post-{j}", "Continuing after compaction.", f"2026-12-20T11:0{j + 1}:00Z",
            fresh=500, cr=60_000 + j * 1000, cw1=500, out=100,
        ))
    _write_jsonl(path, rows)


def _make_codex_session(path: Path) -> None:
    rows = [
        {"type": "session_meta", "timestamp": "2026-12-20T12:00:00Z", "payload": {"cwd": "/repo", "model": "gpt-5.3-codex"}},
        {"type": "response_item", "timestamp": "2026-12-20T12:00:01Z", "payload": {"type": "message", "role": "user", "content": "Inspect build."}},
        {"type": "response_item", "timestamp": "2026-12-20T12:00:02Z", "payload": {"type": "message", "role": "assistant", "content": "Done inspecting."}},
        {
            "type": "event_msg",
            "timestamp": "2026-12-20T12:00:03Z",
            "payload": {
                "type": "token_count",
                "info": {
                    "total_token_usage": {"input_tokens": 165_000, "cached_input_tokens": 160_000, "output_tokens": 200},
                    "last_token_usage": {"input_tokens": 165_000, "cached_input_tokens": 160_000, "output_tokens": 200},
                },
            },
        },
    ]
    for i in range(1, 25):
        rows.append({
            "type": "event_msg",
            "timestamp": f"2026-12-20T12:{i:02d}:00Z",
            "payload": {
                "type": "token_count",
                "info": {
                    "total_token_usage": {"input_tokens": 165_000 * (i + 1), "cached_input_tokens": 160_000 * (i + 1), "output_tokens": 200 * (i + 1)},
                    "last_token_usage": {"input_tokens": 165_000, "cached_input_tokens": 160_000, "output_tokens": 200},
                },
            },
        })
    _write_jsonl(path, rows)


def test_milestone_oracle_causal_blockers_epoch_reset_and_beyond_10_calls(tmp_path):
    _make_rich_claude_session(tmp_path / "sess_claude_01.jsonl", num_followup=35)
    _make_codex_session(tmp_path / "sess_codex_01.jsonl")

    report, paths = mo.analyze_milestone_folder(tmp_path)
    assert len(paths) == 2
    assert report["aggregates_only"] is True
    assert report["selection"]["sessions"] == 2
    assert report["selection"]["sessions_by_runtime"] == {"claude": 1, "codex": 1}
    assert report["selection"]["full_compactions"] == 1
    assert report["calibration"]["survival_model_confident"] is False

    r150 = report["by_threshold"]["150000"]
    assert r150["eligible_boundaries"] >= 2
    assert r150["refused_boundaries"] >= 2
    assert "failing_check_mid_fix" in r150["blocker_counts"]
    assert "unanswered_question" in r150["blocker_counts"]
    # Beyond-10-call follow-ups must be counted (35 Claude + 24 Codex > 50, NOT capped at 10!)
    assert r150["later_requests"] >= 50
    assert r150["full_equivalent_hits"] > 20.0
    assert r150["scenarios"]["low"]["net_units"] >= r150["scenarios"]["base"]["net_units"] >= r150["scenarios"]["high"]["net_units"]
    # Missing recovery/retention evidence must keep verdict unknown (never pass)
    assert r150["delayed_recovery_failures"] == "unknown"
    assert r150["outcome_regressions"] == "unknown"
    assert r150["trial_verdict"] != "pass"

    # Hindsight ceiling and holdout reported separately
    assert report["hindsight_ceiling"]["net_units"] >= 0.0
    assert report["holdout"]["train_sessions"] + report["holdout"]["holdout_sessions"] == 2


def test_milestone_oracle_expect_v2_rejects_mismatch_with_fixed_error(tmp_path):
    _make_rich_claude_session(tmp_path / "secret_canary_file_8821.jsonl", num_followup=5)
    proc = subprocess.run(
        [
            sys.executable, "-I", "-S", "-B",
            str(REPO / "scripts" / "milestone_oracle.py"),
            str(tmp_path),
            "--thresholds", "150000,200000,250000,300000",
            "--expect-oracle-v2", "--aggregates-only",
        ],
        capture_output=True, text=True,
    )
    assert proc.returncode == 3
    assert proc.stdout == ""
    assert "oracle_v2_selection_mismatch" in proc.stderr
    assert "secret_canary_file_8821" not in proc.stderr
    assert str(tmp_path) not in proc.stderr


def test_milestone_oracle_expect_v2_passes_exact_synthetic_v2_totals(tmp_path):
    """Construct a tiny 12-session (9 Claude + 3 Codex) synthetic corpus matching EVERY
    exact oracle-v2 invariant: 3,211 usage requests, 993,288,646 cache_read,
    11,134,861 1h writes, 0 5m writes, 5 full compactions, 136,669,641.60 ref units."""
    # Exact target units:
    # cache_read * 0.1 = 99,328,864.60
    # write_1h * 2.0   = 22,269,722.00
    # sum so far       = 121,598,586.60
    # remaining units  = 136,669,641.60 - 121,598,586.60 = 15,071,055.00
    # Put 15,071,055 fresh_input (1.0x) and 0 output -> EXACT 136,669,641.60!
    total_reqs = 3211
    claude_reqs_per = 300  # 9 * 300 = 2700
    codex_reqs = [170, 170, 171]  # sum = 511; 2700 + 511 = 3211

    rem_cr = 993_288_646
    rem_w1 = 11_134_861
    rem_fresh = 15_071_055

    # 9 Claude sessions (put 5 full compactions in session 0)
    for s in range(9):
        rows = [_claude_user("Task start.", "2026-12-20T09:00:00Z")]
        for r in range(claude_reqs_per):
            cr_val = rem_cr if (s == 0 and r == 0) else 0
            w1_val = rem_w1 if (s == 0 and r == 0) else 0
            fr_val = rem_fresh if (s == 0 and r == 0) else 0
            if s == 0 and r == 0:
                rem_cr = rem_w1 = rem_fresh = 0
            rows.append(_claude_asst(
                f"c-{s}-{r}", "Work completed.", f"2026-12-20T09:{r // 60:02d}:{r % 60:02d}Z",
                fresh=fr_val, cr=cr_val, cw1=w1_val, cw5=0, out=0,
            ))
            if s == 0 and r in (10, 20, 30, 40, 50):
                rows.append({
                    "type": "system", "subtype": "compact_boundary",
                    "timestamp": f"2026-12-20T09:{r // 60:02d}:{r % 60:02d}Z",
                    "uuid": f"cb-{r}",
                    "compactMetadata": {"trigger": "auto", "preTokens": 220_000, "postTokens": 55_000},
                })
        _write_jsonl(tmp_path / f"claude_{s:02d}.jsonl", rows)

    # 3 Codex sessions
    for s, nreq in enumerate(codex_reqs):
        rows = [
            {"type": "session_meta", "timestamp": "2026-12-20T10:00:00Z", "payload": {"cwd": "/repo", "model": "gpt-5.3-codex"}},
            {"type": "response_item", "timestamp": "2026-12-20T10:00:01Z", "payload": {"type": "message", "role": "user", "content": "Go."}},
        ]
        for r in range(nreq):
            rows.append({
                "type": "event_msg",
                "timestamp": f"2026-12-20T10:{r // 60:02d}:{r % 60:02d}Z",
                "payload": {
                    "type": "token_count",
                    "info": {
                        "total_token_usage": {"input_tokens": r + 1, "cached_input_tokens": 0, "output_tokens": 0},
                        "last_token_usage": {"input_tokens": 0, "cached_input_tokens": 0, "output_tokens": 0},
                    },
                },
            })
        _write_jsonl(tmp_path / f"codex_{s:02d}.jsonl", rows)

    proc = subprocess.run(
        [
            sys.executable, "-I", "-S", "-B",
            str(REPO / "scripts" / "milestone_oracle.py"),
            str(tmp_path),
            "--thresholds", "150000,200000,250000,300000",
            "--expect-oracle-v2", "--aggregates-only", "--json",
        ],
        capture_output=True, text=True, check=True,
    )
    report = json.loads(proc.stdout)
    assert report["selection"]["validated_oracle_v2"] is True
    assert report["selection"]["sessions"] == 12
    assert report["selection"]["requests_with_usage"] == 3211
    assert report["selection"]["reference_units_total"] == 136_669_641.60
    assert report["calibration"]["observed_full_compactions"] == 5
    assert report["calibration"]["survival_model_confident"] is False
    assert report["privacy_self_check"] == "passed"


def test_milestone_oracle_privacy_catches_short_and_long_canaries(tmp_path):
    short_canary = "x9k7q2z1"
    long_canary = "SUPER_SECRET_PROJECT_CANARY_TOKEN_0123456789_XYZ"
    p = tmp_path / f"{short_canary}.jsonl"
    _make_rich_claude_session(p, num_followup=12)
    # Plant long canary in transcript user text
    with p.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(_claude_user(f"Use key {long_canary} and {short_canary}", "2026-12-20T11:30:00Z")) + "\n")

    # Isolated CLI output must contain neither canary and pass privacy check
    proc = subprocess.run(
        [
            sys.executable, "-I", "-S", "-B",
            str(REPO / "scripts" / "milestone_oracle.py"),
            str(tmp_path),
            "--thresholds", "150000,200000,250000,300000",
            "--aggregates-only",
        ],
        capture_output=True, text=True, check=True,
    )
    assert short_canary not in proc.stdout
    assert long_canary not in proc.stdout
    assert "Privacy self-check: passed" in proc.stdout

    # Direct negative proof: privacy_self_check catches a short 8-char canary!
    report, paths = mo.analyze_milestone_folder(tmp_path)
    leaked_text = json.dumps(report) + f"\n{short_canary}"
    with pytest.raises(fmt.PrivacyCheckError):
        fmt.privacy_self_check(leaked_text, report, paths, allowed_strings=mo.ALLOWED_REPORT_STRINGS, check_short=True)

    # Also verify non-allowlisted string inside report dict fails closed
    bad_report = dict(report)
    bad_report["privacy_self_check"] = short_canary
    with pytest.raises(fmt.PrivacyCheckError):
        fmt.privacy_self_check(json.dumps(bad_report), bad_report, paths, allowed_strings=mo.ALLOWED_REPORT_STRINGS, check_short=True)


def test_parser_without_observer_preserves_oracle_workload_byte_for_byte(tmp_path):
    _make_rich_claude_session(tmp_path / "sess_a.jsonl", num_followup=15)
    _make_codex_session(tmp_path / "sess_b.jsonl")

    r1, _ = ow.analyze_folder(tmp_path)
    # Run milestone_oracle (uses observer) then re-run analyze_folder (no observer)
    mo.analyze_milestone_folder(tmp_path)
    r2, _ = ow.analyze_folder(tmp_path)
    assert json.dumps(r1, sort_keys=True) == json.dumps(r2, sort_keys=True)
