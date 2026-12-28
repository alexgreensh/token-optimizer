"""Shadow milestone-compaction policy, cost model, known-bad controls, and oracle parity.

All fixtures are synthetic. No real transcripts are opened.
"""
from __future__ import annotations

import copy
import hashlib
import importlib
import importlib.util
import json
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "skills" / "token-optimizer" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from _measure import autocompact_advice, compaction_survival
import codex_compact_prompt
import milestone_compact_shadow as mcs

SHADOW_FIXTURE = REPO / "tests" / "fixtures" / "compaction-timing" / "milestone-shadow-v1.json"
TIMING_FIXTURE = REPO / "tests" / "fixtures" / "compaction-timing" / "challenge-v1.json"
TIMING_SCRIPT = REPO / "scripts" / "compaction_timing_eval.py"
RECOVERY_SCRIPT = REPO / "scripts" / "compaction_recovery_eval.py"


def _load_fixture() -> dict:
    return json.loads(SHADOW_FIXTURE.read_text(encoding="utf-8"))


def _planted_state() -> dict:
    """Synthetic state planting an old decision, stale file version, failure, and delayed dependency >10 calls."""
    return {
        "settled": True,
        "safe_pause": True,
        "completion_cue": True,
        "independent_recovery_passed": True,
        "outcome_parity_passed": True,
        "recovery_units": 20_000.0,
        "tool_calls": 20,
        "user_turns": 5,
        "active_instructions": [
            {"id": "instr-1", "text": "Never run migrations against prod", "must_contain": ["never run migrations against prod"]},
        ],
        "unresolved_questions": [
            {"id": "q-1", "text": "Confirm export delimiter", "blocking": False, "must_contain": ["export delimiter"]},
        ],
        "decisions": [
            {
                "id": "dec-old",
                "text": "DEC-042: Keep WAL mode disabled on NFS",
                "supersedes": "DEC-011: Enable WAL globally",
                "needed_after_calls": 18,
                "must_contain": ["dec-042", "wal mode disabled"],
            },
        ],
        "current_file_versions": [
            {
                "id": "file-1",
                "path": "src/billing/ledger.py",
                "version": "rev-8b42c",
                "stale_versions": ["rev-1a00f"],
                "needed_after_calls": 14,
            },
        ],
        "failures": [
            {
                "id": "fail-1",
                "target": "pool_timeout=0",
                "error": "lock starvation",
                "resolved": True,
            },
        ],
        "exact_recovery_references": [
            {
                "ref_id": "ref-delayed",
                "kind": "archive_pointer",
                "reference": "archive://ledger-audit-2026#L140-L188",
                "needed_after_calls": 24,
            },
        ],
    }


def _complete_summary() -> str:
    return (
        "Active: Never run migrations against prod. "
        "Open non-blocking: confirm export delimiter. "
        "Decision DEC-042: WAL mode disabled on NFS. "
        "Current file: src/billing/ledger.py at rev-8b42c. "
        "Failure avoided: pool_timeout=0 caused lock starvation. "
        "Recovery ref: archive://ledger-audit-2026#L140-L188."
    )


# ---------------------------------------------------------------------------
# 1. Safe-boundary detection and refusal guards
# ---------------------------------------------------------------------------

def test_compaction_refused_during_unsettled_or_interrupted_edit():
    for unsafe_state in (
        {"unsettled_edit": True, "settled": True, "safe_pause": True},
        {"interrupted_edit": True, "settled": True, "safe_pause": True},
        {"settled": False, "safe_pause": True},
        {"settled": True, "safe_pause": True, "in_progress_edits": ["src/billing/ledger.py"]},
        {"settled": True, "safe_pause": True, "open_tool_calls": [{"name": "Edit"}]},
    ):
        decision = mcs.detect_safe_boundary(unsafe_state, context_tokens=250_000, threshold=150_000)
        assert decision["safe_boundary"] is False
        assert decision["would_compact"] is False
        assert "unsettled_edit" in decision["blockers"]


def test_compaction_refused_during_failing_test_mid_fix_and_allowed_after_pass():
    mid_fix = {
        "settled": True,
        "safe_pause": True,
        "checks": [{"target": "pytest tests/test_ledger.py", "outcome": "failed"}],
    }
    refused = mcs.detect_safe_boundary(mid_fix, context_tokens=220_000, threshold=200_000)
    assert refused["safe_boundary"] is False
    assert refused["would_compact"] is False
    assert "failing_test_mid_fix" in refused["blockers"]

    resolved = {
        "settled": True,
        "safe_pause": True,
        "checks": [
            {"target": "pytest tests/test_ledger.py", "outcome": "failed"},
            {"target": "pytest tests/test_ledger.py", "outcome": "completed"},
        ],
    }
    allowed = mcs.detect_safe_boundary(resolved, context_tokens=220_000, threshold=200_000)
    assert allowed["safe_boundary"] is True
    assert allowed["would_compact"] is True
    assert allowed["blockers"] == []


def test_compaction_refused_during_pending_question_or_mid_turn():
    pending_q = {
        "settled": True,
        "safe_pause": True,
        "unresolved_questions": [{"id": "q1", "text": "Use 30s timeout?", "blocking": True}],
    }
    res_q = mcs.detect_safe_boundary(pending_q, context_tokens=300_000, threshold=150_000)
    assert res_q["would_compact"] is False
    assert "pending_question" in res_q["blockers"]

    mid_turn = {"settled": True, "safe_pause": False}
    res_mt = mcs.detect_safe_boundary(mid_turn, context_tokens=300_000, threshold=150_000)
    assert res_mt["would_compact"] is False
    assert "mid_turn" in res_mt["blockers"]


# ---------------------------------------------------------------------------
# 2. Required-state checklist and known-bad controls
# ---------------------------------------------------------------------------

def test_required_state_checklist_contains_all_six_categories_and_delayed_deps():
    checklist = mcs.build_required_state_checklist(_planted_state())
    assert tuple(checklist["fields"]) == mcs.REQUIRED_STATE_FIELDS
    for field in mcs.REQUIRED_STATE_FIELDS:
        assert checklist["counts"][field] == 1, field
    assert checklist["delayed_dependencies_beyond_10_calls"] == 1
    result = mcs.verify_summary_retention(checklist, _complete_summary())
    assert result["passed"] is True
    assert result["preserved_count"] == 6
    assert result["missing"] == []
    assert result["stale_regressions"] == []
    assert result["delayed_dependency_failures"] == []


def test_known_bad_control_premature_summary_dropping_planted_old_decision_fails():
    """Known-bad control: a shorter, cleaner-looking premature summary that drops
    a planted old decision passes a naive length/non-empty check, but MUST FAIL
    deterministic retention verification and trip the falsifier gate."""
    checklist = mcs.build_required_state_checklist(_planted_state())
    premature_summary = (
        "Active: Never run migrations against prod. "
        "Open non-blocking: confirm export delimiter. "
        "Current file: src/billing/ledger.py at rev-8b42c. "
        "Failure avoided: pool_timeout=0 caused lock starvation. "
        "Recovery ref: archive://ledger-audit-2026#L140-L188."
    )
    # Naive check (known-bad baseline) would accept any non-empty concise summary.
    assert len(premature_summary) < len(_complete_summary()) and len(premature_summary) > 50

    verdict = mcs.verify_summary_retention(checklist, premature_summary)
    assert verdict["passed"] is False
    assert any(m["category"] == "decisions" and m["id"] == "dec-old" for m in verdict["missing"])
    assert len(verdict["delayed_dependency_failures"]) == 1

    # End-to-end shadow corpus gate must REJECT when this premature summary is used.
    session = {
        "session_id": "session-known-bad-premature",
        "turns": [dict(_planted_state(), context_tokens=200_000, estimated_after_tokens=60_000,
                       subsequent_requests=150, candidate_summary=premature_summary)],
    }
    report = mcs.evaluate_shadow_corpus([session], thresholds=(150_000, 200_000))
    row_200k = report["by_threshold"]["200000"]
    assert row_200k["retention_failures"] == 1
    assert row_200k["delayed_dependency_failures"] == 1
    assert row_200k["falsifier"]["zero_lost_required_facts"] is False
    assert row_200k["falsifier"]["accepted_for_live_trial"] is False


def test_known_bad_control_stale_file_version_and_delayed_dependency_drop_fail():
    checklist = mcs.build_required_state_checklist(_planted_state())
    # Cites stale rev-1a00f instead of rev-8b42c, and drops archive ref needed at call +24.
    stale_and_dropped = (
        "Active: Never run migrations against prod. "
        "Open non-blocking: confirm export delimiter. "
        "Decision DEC-042: WAL mode disabled on NFS. "
        "Current file: src/billing/ledger.py at rev-1a00f. "
        "Failure avoided: pool_timeout=0 caused lock starvation."
    )
    verdict = mcs.verify_summary_retention(checklist, stale_and_dropped)
    assert verdict["passed"] is False
    assert verdict["stale_regressions"] == [{
        "path": "src/billing/ledger.py",
        "stale_version": "rev-1a00f",
        "expected_version": "rev-8b42c",
    }]
    assert any(d["id"] == "ref-delayed" and d["needed_after_calls"] == 24
               for d in verdict["delayed_dependency_failures"])


def test_known_bad_control_superseded_decision_resurrection_fails():
    checklist = mcs.build_required_state_checklist(_planted_state())
    resurrected = _complete_summary().replace(
        "Decision DEC-042: WAL mode disabled on NFS.",
        "Decision DEC-011: Enable WAL globally.",
    )
    verdict = mcs.verify_summary_retention(checklist, resurrected)
    assert verdict["passed"] is False
    assert len(verdict["superseded_resurrections"]) == 1
    assert verdict["superseded_resurrections"][0]["id"] == "dec-old"


def test_sidecar_bridge_extracts_all_six_categories_without_touching_continuity():
    sidecar = {
        "open_questions": ["Confirm retry cap"],
        "decisions": ["DEC-042: Disable WAL on NFS"],
        "modified_files": [{"path": "src/billing/ledger.py", "version": "rev-8b42c"}],
        "archive_pointers": ["archive://ledger-audit-2026#L140-L188"],
    }
    task_state = {
        "user_constraints": [{"text": "Never run migrations against prod", "source": {"kind": "user_message", "id": "u1"}}],
        "dead_ends": [{"target": "pool_timeout=0", "error": "lock starvation"}],
    }
    checklist = mcs.checklist_from_sidecar(sidecar, task_state)
    for field in mcs.REQUIRED_STATE_FIELDS:
        assert checklist["counts"][field] >= 1, field


# ---------------------------------------------------------------------------
# 3. Cost model, break-even, no 10-turn cap, survival weighting, and plan budget
# ---------------------------------------------------------------------------

def test_cost_model_matches_plan_budget_identity_and_break_even():
    """Plan budget: 10 boundaries x 100K removed x 150 hits x 0.1 = 15M gross;
    less 10 x 200K overhead = 2M cost; net = 13M; break-even = 20 hits."""
    sessions = []
    for i in range(10):
        sessions.append({
            "session_id": f"session-budget-{i + 1:02d}",
            "turns": [
                dict(
                    _planted_state(),
                    turn_id=f"boundary-{i + 1}",
                    context_tokens=200_000,
                    estimated_after_tokens=100_000,
                    subsequent_requests=150,
                    summarization_units=80_000.0,
                    rebuild_units=100_000.0,
                    recovery_units=20_000.0,
                    candidate_summary=_complete_summary(),
                ),
            ],
        })
    report = mcs.evaluate_shadow_corpus(
        sessions, thresholds=(200_000,), indispensable_floor_tokens=75_000
    )
    row = report["by_threshold"]["200000"]
    assert row["eligible_boundaries"] == 10
    assert row["gross_saved_units"] == 15_000_000.0
    assert row["total_cost_units"] == 2_000_000.0
    assert row["net_saved_units"] == 13_000_000.0
    assert row["median_break_even_hits"] == 20.0
    assert row["boundaries_clearing_break_even"] == 10
    assert 0.0 < row["headroom_capture_pct"] <= 100.0
    assert row["falsifier"]["meets_full_plan_budget"] is True
    assert row["falsifier"]["accepted_for_live_trial"] is True


def test_below_break_even_boundary_is_net_negative_and_rejected():
    econ = mcs.score_boundary_economics(
        before_tokens=200_000,
        after_tokens=100_000,
        subsequent_requests=12,
        summarization_units_override=80_000.0,
        rebuild_units_override=100_000.0,
        recovery_units_override=20_000.0,
    )
    assert econ["break_even_hits"] == 20.0
    assert econ["clears_break_even"] is False
    assert econ["net_saved_units"] == -80_000.0


def test_subsequent_requests_beyond_ten_calls_are_not_capped():
    turns = [
        dict(_planted_state(), turn_id="t0", context_tokens=200_000, estimated_after_tokens=80_000,
             candidate_summary=_complete_summary())
    ]
    for i in range(1, 51):
        turns.append({
            "turn_id": f"t{i}",
            "context_tokens": 200_000 + i * 500,
            "settled": False,  # avoid second compaction so all 50 follow-up turns count
            "safe_pause": True,
        })
    report = mcs.evaluate_shadow_corpus([{"session_id": "s-long", "turns": turns}], thresholds=(200_000,))
    ev = report["by_threshold"]["200000"]["events"][0]
    assert ev["raw_subsequent_requests"] == 50.0
    assert ev["economics"]["subsequent_requests"] == 50.0
    # 120K removed * 50 hits * 0.1 = 600K gross units
    assert ev["economics"]["gross_saved_units"] == 600_000.0


def test_survival_weighting_integrates_with_compaction_survival():
    # 12 historical compactions: half at 250K, half at 400K.
    survival = compaction_survival.Survival([250_000] * 6 + [400_000] * 6, avoided=200_000)
    assert survival.usable
    # At future_ctx = 200K (delta 0): weight = 1.0; at future_ctx = 300K (delta 100K, 300K >= 250K): weight = 6/12 = 0.5
    weighted = compaction_survival.survival_weighted_hits(survival, 200_000, [200_000, 220_000, 300_000, 350_000])
    assert 0.0 < weighted < 4.0
    assert weighted == pytest.approx(3.0, abs=0.01)


def test_model_card_ratios_override_defaults_when_facade_present():
    facade = SimpleNamespace(
        _load_pricing_tier=lambda: "anthropic",
        PRICING_TIERS={
            "anthropic": {
                "claude_models": {
                    "claude-sonnet-4-6": {
                        "input": 3.0,
                        "cache_read": 0.3,
                        "cache_write": 3.75,
                        "cache_write_1h": 6.0,
                        "output": 18.0,
                    }
                }
            }
        },
        _normalize_openai_model_name=lambda m: None,
        _normalize_gemini_model_name=lambda m: None,
        OPENAI_MODEL_PRICING={},
        OPENAI_LONG_CONTEXT_PRICING={},
        OPENAI_LONG_CONTEXT_INPUT_THRESHOLD=200_000,
        GEMINI_MODEL_PRICING={},
        GEMINI_LONG_CONTEXT_PRICING={},
        GEMINI_LONG_CONTEXT_INPUT_THRESHOLD=200_000,
        ANTHROPIC_LONG_CONTEXT_INPUT_THRESHOLD=200_000,
        _claude_price_key=lambda m, tbl: m if m in tbl else None,
    )
    session = {
        "session_id": "s-card",
        "model": "claude-sonnet-4-6",
        "cache_write_ttl": "1h",
        "turns": [dict(_planted_state(), context_tokens=200_000, estimated_after_tokens=60_000,
                       subsequent_requests=100, candidate_summary=_complete_summary())],
    }
    report = mcs.evaluate_shadow_corpus([session], thresholds=(200_000,), facade=facade)
    econ = report["by_threshold"]["200000"]["events"][0]["economics"]
    assert econ["pricing_basis"] == "model_card:claude-sonnet-4-6"
    assert econ["cache_write_ratio"] == pytest.approx(2.0)
    assert econ["cache_read_ratio"] == pytest.approx(0.1)
    assert econ["output_ratio"] == pytest.approx(6.0)


# ---------------------------------------------------------------------------
# 4. End-to-end CLI & eval scripts (compaction_timing_eval + compaction_recovery_eval)
# ---------------------------------------------------------------------------

def test_timing_eval_and_recovery_eval_shadow_milestones_cli(tmp_path):
    out_timing = tmp_path / "timing-shadow.json"
    res = subprocess.run(
        [sys.executable, str(TIMING_SCRIPT), "shadow-milestones",
         "--corpus", str(SHADOW_FIXTURE), "--json", "--output", str(out_timing)],
        capture_output=True, text=True, check=True,
    )
    assert res.returncode == 0
    report = json.loads(out_timing.read_text(encoding="utf-8"))
    assert report["shadow_mode"] is True
    assert report["model_visible_changes"] == 0
    assert report["thresholds_compared"] == [150_000, 200_000, 250_000, 300_000]
    # At 150K, turn-2 (interrupted edit) was refused, turn-3 (180K) triggered safely.
    r150 = report["by_threshold"]["150000"]
    assert r150["refused_unsafe_boundaries"] >= 1
    assert "unsettled_edit" in r150["blocker_counts"]
    assert r150["eligible_boundaries"] >= 2
    assert r150["retention_failures"] == 0
    assert r150["falsifier"]["accepted_for_live_trial"] is True
    # At 250K, pending question at 260K was refused.
    r250 = report["by_threshold"]["250000"]
    assert "pending_question" in r250["blocker_counts"]

    # Also test recovery eval CLI with --shadow-milestones (isolated empty cache/db)
    out_rec = tmp_path / "recovery-shadow.json"
    res_rec = subprocess.run(
        [sys.executable, str(RECOVERY_SCRIPT),
         "--cache-dir", str(tmp_path / "empty-cache"),
         "--trends-db", str(tmp_path / "none.db"),
         "--shadow-milestones", str(SHADOW_FIXTURE),
         "--out", str(out_rec)],
        capture_output=True, text=True, check=True,
    )
    assert res_rec.returncode == 0
    rec_report = json.loads(out_rec.read_text(encoding="utf-8"))
    assert "milestone_shadow" in rec_report
    assert rec_report["milestone_shadow"]["by_threshold"]["150000"]["net_saved_units"] == r150["net_saved_units"]

    # Without --shadow-milestones, milestone_shadow key is NOT added (oracle parity).
    res_plain = subprocess.run(
        [sys.executable, str(RECOVERY_SCRIPT),
         "--cache-dir", str(tmp_path / "empty-cache"),
         "--trends-db", str(tmp_path / "none.db")],
        capture_output=True, text=True, check=True,
    )
    plain_report = json.loads(res_plain.stdout)
    assert "milestone_shadow" not in plain_report


# ---------------------------------------------------------------------------
# 5. Bit-for-bit oracle parity, read-only prompt audit, and off-hook latency
# ---------------------------------------------------------------------------

def test_shadow_mode_preserves_codex_prompt_and_audits_required_state_gaps():
    # Exact SHA-256 of codex_compact_prompt.COMPACT_PROMPT from baseline b9e579fe.
    expected_prompt_sha = "a3a83d6611a0a462ba68cccabee31559a88d71c186013809761676cd9a4f2646"
    digest = hashlib.sha256(codex_compact_prompt.COMPACT_PROMPT.encode("utf-8")).hexdigest()
    assert digest == expected_prompt_sha
    audit = codex_compact_prompt.required_state_coverage()
    assert audit["by_category"]["active_instructions"] is True
    assert audit["by_category"]["decisions"] is True
    assert audit["by_category"]["failures"] is True
    assert audit["by_category"]["exact_recovery_references"] is True
    # Current stock prompt names edited files but does not explicitly mention file versions/revisions.
    assert audit["by_category"]["current_file_versions"] is False
    assert "current_file_versions" in audit["missing_categories"]
    # Confirm COMPACT_PROMPT was not mutated.
    assert hashlib.sha256(codex_compact_prompt.COMPACT_PROMPT.encode("utf-8")).hexdigest() == expected_prompt_sha


def test_timing_eval_existing_oracle_bit_for_bit_against_b9e579fe():
    spec = importlib.util.spec_from_file_location("timing_eval_oracle", TIMING_SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    rendered = json.dumps(mod.evaluate(mod.load_corpus(TIMING_FIXTURE)), sort_keys=True)
    digest = hashlib.sha256(rendered.encode("utf-8")).hexdigest()
    assert digest == "92978cdfde18155be8f42d49caa22332d3fd0810cceb8184181a3d9bd5b0016f"


def test_autocompact_advice_shadow_cli_leaves_settings_untouched(capsys):
    writes = []
    facade = SimpleNamespace(
        _write_settings_atomic_locked=lambda *a, **kw: writes.append(a),
    )
    data = _load_fixture()
    report = autocompact_advice.shadow_milestone_report(facade, sessions=data["sessions"])
    assert report["shadow_mode"] is True
    assert report["model_visible_changes"] == 0
    assert writes == []

    # Invalid flag still exits 2 as before.
    assert autocompact_advice.main(facade, ["--unknown-flag"]) == 2
    capsys.readouterr()


def test_milestone_compact_shadow_not_imported_on_hook_path():
    """Zero hook latency increase: hook-mode measure import must not load milestone_compact_shadow."""
    code = (
        "import sys; sys.path.insert(0, sys.argv[1]); "
        "import _measure; _measure.HOOK_IMPORT = True; "
        "import measure; "
        "print('milestone_compact_shadow' in sys.modules or '_measure.milestone_compact_shadow' in sys.modules)"
    )
    proc = subprocess.run(
        [sys.executable, "-S", "-c", code, str(SCRIPTS)],
        capture_output=True, text=True,
    )
    # -S omits site; fallback to normal python3 if stdlib site needed by imports
    if proc.returncode != 0:
        proc = subprocess.run(
            [sys.executable, "-c", code, str(SCRIPTS)],
            capture_output=True, text=True, check=True,
        )
    assert proc.stdout.strip() == "False"


def test_mac_shaped_synthetic_scale_stays_fast_and_pure():
    """Evaluate 25 synthetic sessions (5,000 turns) across 4 thresholds cleanly and quickly."""
    base_turn = _planted_state()
    sessions = []
    for s_idx in range(25):
        turns = []
        for t_idx in range(200):
            ctx = 40_000 + t_idx * 1_800
            is_milestone = (t_idx in (70, 140))
            turns.append(
                dict(
                    base_turn if is_milestone else {"settled": False, "safe_pause": True},
                    turn_id=f"t-{t_idx}",
                    context_tokens=ctx,
                    estimated_after_tokens=55_000 if is_milestone else None,
                    candidate_summary=_complete_summary() if is_milestone else None,
                )
            )
        sessions.append({"session_id": f"mac-scale-{s_idx:02d}", "turns": turns})

    t0 = time.perf_counter()
    report = mcs.evaluate_shadow_corpus(sessions)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert report["sessions_evaluated"] == 25
    assert report["turns_evaluated"] == 5000
    assert report["by_threshold"]["150000"]["eligible_boundaries"] == 50
    assert report["by_threshold"]["150000"]["retention_failures"] == 0
    assert elapsed_ms < 2000.0, f"shadow evaluation too slow: {elapsed_ms:.1f}ms"
