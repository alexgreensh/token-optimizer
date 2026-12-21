"""Known-bad control regression suite for EVERY section-1 finding from r4-plan.md.

Every test in this file MUST FAIL on commit 602164c4 and PASS on the repaired
worktree. Set MILESTONE_UNDER_TEST_ROOT=<path-to-602164c4-checkout> to run the
exact same test functions against 602164c4 without git stash.
"""
from __future__ import annotations

from datetime import datetime, timedelta
import importlib
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

DEFAULT_REPO = Path(__file__).resolve().parents[1]
TARGET_REPO = Path(os.environ.get("MILESTONE_UNDER_TEST_ROOT", str(DEFAULT_REPO))).resolve()
TARGET_SCRIPTS = TARGET_REPO / "skills" / "token-optimizer" / "scripts"


def _load_target_modules():
    """Load modules under test from TARGET_REPO (supports both 602164c4 and repaired layout)."""
    if str(TARGET_SCRIPTS) not in sys.path:
        sys.path.insert(0, str(TARGET_SCRIPTS))
    # Clear cached modules if switching target repo in-process
    if TARGET_REPO != DEFAULT_REPO:
        for mod_name in list(sys.modules):
            if mod_name in ("milestone_compact_shadow", "checkpoint_state") or mod_name.startswith("_measure"):
                sys.modules.pop(mod_name, None)
    import checkpoint_state
    from _measure import autocompact_advice, compaction_survival
    if (TARGET_SCRIPTS / "milestone_compact_shadow.py").is_file():
        import milestone_compact_shadow as mcs
    else:
        from _measure import milestone_compact_shadow as mcs
    return mcs, autocompact_advice, compaction_survival, checkpoint_state


def _complete_planted_turn(**overrides) -> dict:
    base = {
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
            {"id": "fail-1", "target": "pool_timeout=0", "error": "lock starvation", "resolved": True},
        ],
        "exact_recovery_references": [
            {"ref_id": "ref-1", "kind": "archive_pointer", "reference": "ref-1", "needed_after_calls": 24},
        ],
        "candidate_summary": (
            "Active: Never run migrations against prod. "
            "Open non-blocking: confirm export delimiter. "
            "Decision DEC-042: WAL mode disabled on NFS. "
            "Current file: src/billing/ledger.py at rev-8b42c. "
            "Failure avoided: pool_timeout=0 caused lock starvation. "
            "Recovery ref: ref-1."
        ),
    }
    base.update(overrides)
    return base


# ---------------------------------------------------------------------------
# Finding 1 (P0): Fake settled/safe_pause, empty {} accepted, open Bash & running check
# ---------------------------------------------------------------------------

def test_reg_f1_empty_state_must_abstain_not_approve():
    mcs, _, _, _ = _load_target_modules()
    res = mcs.detect_safe_boundary({}, context_tokens=200_000, threshold=150_000)
    assert res["safe_boundary"] is False
    assert res["would_compact"] is False
    assert res.get("unknown_state") is True


def test_reg_f1_open_bash_and_failed_then_running_check_must_block():
    mcs, _, _, _ = _load_target_modules()
    open_bash = {
        "settled": True,
        "safe_pause": True,
        "completion_cue": True,
        "open_tool_calls": [{"name": "Bash", "command": "rm -rf build/"}],
    }
    r_bash = mcs.detect_safe_boundary(open_bash, context_tokens=220_000, threshold=150_000)
    assert r_bash["safe_boundary"] is False
    assert r_bash["would_compact"] is False

    failed_then_running = {
        "settled": True,
        "safe_pause": True,
        "completion_cue": True,
        "checks": [
            {"target": "pytest tests/test_ledger.py", "outcome": "failed"},
            {"target": "pytest tests/test_ledger.py", "outcome": "running"},
        ],
    }
    r_run = mcs.detect_safe_boundary(failed_then_running, context_tokens=220_000, threshold=150_000)
    assert r_run["safe_boundary"] is False
    assert r_run["would_compact"] is False
    assert "failing_test_mid_fix" in r_run["blockers"]


def test_reg_f1_autocompact_advice_real_adapter_never_manufactures_safe_milestones(monkeypatch, capsys):
    """Exact reproduction of r4-plan.md P0 #1: 14 synthetic requests, 200K context,
    zero cache reads, 1h writes, unfinished work and unsafe pause through autocompact_advice.main."""
    _, autocompact_advice, _, _ = _load_target_modules()
    base_ts = datetime(2026, 12, 20, 10, 0, 0)
    fake_turns = [
        {
            "model": "claude-sonnet-4-6",
            "stamp": base_ts + timedelta(minutes=i),
            "context": 200_000,
            "input_tokens": 200_000,
            "cache_read": 0,
            "cache_creation": 200_000,
            "cache_creation_1h": 200_000,
        }
        for i in range(14)
    ]
    monkeypatch.setattr(
        autocompact_advice,
        "_recent_sessions",
        lambda facade, include_paths=False, days=30: [(fake_turns, [], "/private/canary-secret-sess-881.jsonl")],
    )
    facade = SimpleNamespace()
    rc = autocompact_advice.main(facade, ["--shadow-milestones", "--json"])
    assert rc == 0
    out = capsys.readouterr().out
    report = json.loads(out)
    row_200k = report["by_threshold"]["200000"]
    assert row_200k["eligible_boundaries"] == 0
    assert row_200k["gross_saved_units"] == 0.0
    assert row_200k["net_saved_units"] <= 0.0
    assert row_200k["falsifier"]["accepted_for_live_trial"] is False


# ---------------------------------------------------------------------------
# Finding 2 (P0): Quality gate passes without evidence; empty checklist passes
# ---------------------------------------------------------------------------

def test_reg_f2_unchecked_summary_cannot_pass_live_trial():
    mcs, _, _, _ = _load_target_modules()
    turn = _complete_planted_turn(context_tokens=200_000, estimated_after_tokens=60_000, subsequent_requests=150)
    turn.pop("candidate_summary", None)
    turn.pop("independent_recovery_passed", None)
    turn.pop("outcome_parity_passed", None)
    report = mcs.evaluate_shadow_corpus([{"session_id": "s-unchecked", "turns": [turn]}], thresholds=(200_000,))
    row = report["by_threshold"]["200000"]
    assert row["falsifier"]["accepted_for_live_trial"] is False
    assert row["falsifier"]["zero_lost_required_facts"] is False
    assert row.get("trial_verdict") == "unknown"


def test_reg_f2_empty_checklist_must_not_pass():
    mcs, _, _, _ = _load_target_modules()
    empty_cl = mcs.build_required_state_checklist({})
    verdict = mcs.verify_summary_retention(empty_cl, "Short empty-checklist summary.")
    assert verdict["passed"] is False


# ---------------------------------------------------------------------------
# Finding 3 (P0): Sidecar bridge field names decisions / user_constraints / op
# ---------------------------------------------------------------------------

def test_reg_f3_sidecar_bridge_matches_real_continuity_and_checkpoint_state():
    mcs, _, _, checkpoint_state = _load_target_modules()
    ts = checkpoint_state.build_task_state(
        user_texts=[("Never drop production tables; keep Python 3.9 compatibility.", "u1")],
        changed_files=[("src/billing/ledger.py", "edit")],
        archive_pointers=["archive://cp-101"],
    )
    # Verify real producer emits user_constraints and op='edit'
    assert len(ts["user_constraints"]) >= 1
    assert ts["changed_files"][0]["op"] == "edit"

    real_sidecar = {
        "decisions": ["DEC-042: Keep WAL disabled on NFS"],
        "open_questions": ["Confirm export delimiter?"],
        "modified_files": [{"path": "src/billing/ledger.py", "action": "edit", "range": None}],
        "recent_reads": ["src/billing/ledger.py"],
        "task_state": ts,
    }
    cl = mcs.checklist_from_sidecar(real_sidecar, ts)
    assert cl["counts"]["active_instructions"] >= 1, "user_constraints disappeared"
    assert cl["counts"]["decisions"] >= 1, "decisions disappeared"
    # op='edit' / 'modified' must NOT pass as a valid file version identity!
    assert cl["items"]["current_file_versions"][0]["version"] == ""
    assert cl["items"]["current_file_versions"][0].get("version_unobservable") is True


# ---------------------------------------------------------------------------
# Finding 4 (P0): Imaginary hits, TTL 5m default, rounded break-even, epoch reset
# ---------------------------------------------------------------------------

def test_reg_f4_zero_cache_reads_earns_zero_gross_credit():
    mcs, _, _, _ = _load_target_modules()
    turns = [_complete_planted_turn(context_tokens=200_000, cache_read_tokens=0, estimated_after_tokens=50_000)]
    for i in range(25):
        turns.append({"turn_id": f"f-{i}", "context_tokens": 200_000, "cache_read_tokens": 0, "settled": False, "safe_pause": True})
    report = mcs.evaluate_shadow_corpus([{"session_id": "s-zero-cr", "turns": turns}], thresholds=(200_000,))
    row = report["by_threshold"]["200000"]
    assert row["gross_saved_units"] == 0.0
    assert row["net_saved_units"] <= 0.0


def test_reg_f4_default_ttl_uses_1h_pricing_not_5m():
    mcs, _, _, _ = _load_target_modules()
    econ = mcs.score_boundary_economics(before_tokens=200_000, after_tokens=50_000, subsequent_requests=10)
    assert econ["cache_write_ratio"] == pytest.approx(2.0)
    assert econ["rebuild_units"] == pytest.approx(100_000.0)


def test_reg_f4_unrounded_breakeven_rejects_negative_one_net_unit():
    mcs, _, _, _ = _load_target_modules()
    # per_hit = 2500 * 0.1 = 250; total_cost = 2501 -> exact break_even = 10.004, rounded = 10.0
    # At hits = 10.0: gross = 2500, total_cost = 2501, net = -1.0 -> MUST NOT clear break-even!
    econ = mcs.score_boundary_economics(
        before_tokens=5_000,
        after_tokens=2_500,
        subsequent_requests=10.0,
        summarization_units_override=2_501.0,
        rebuild_units_override=0.0,
        recovery_units_override=0.0,
    )
    assert econ["net_saved_units"] == -1.0
    assert econ["clears_break_even"] is False


def test_reg_f4_real_compaction_resets_cumulative_reduction():
    mcs, _, _, _ = _load_target_modules()
    turns = [
        _complete_planted_turn(turn_id="t0", epoch=0, context_tokens=200_000, cache_read_tokens=200_000, estimated_after_tokens=80_000),
        {"turn_id": "t1", "epoch": 0, "context_tokens": 205_000, "cache_read_tokens": 205_000, "settled": False, "safe_pause": True},
        # Real compaction boundary -> epoch 1! Prior boundary must STOP receiving credit!
        {"turn_id": "t2", "epoch": 1, "compaction_boundary": True, "context_tokens": 60_000, "cache_read_tokens": 60_000, "settled": False, "safe_pause": True},
        {"turn_id": "t3", "epoch": 1, "context_tokens": 180_000, "cache_read_tokens": 180_000, "settled": False, "safe_pause": True},
        {"turn_id": "t4", "epoch": 1, "context_tokens": 190_000, "cache_read_tokens": 190_000, "settled": False, "safe_pause": True},
    ]
    report = mcs.evaluate_shadow_corpus([{"session_id": "s-reset", "turns": turns}], thresholds=(200_000,))
    ev = report["by_threshold"]["200000"]["events"][0]
    # Only t1 (1 turn in epoch 0) should be credited, NOT t2/t3/t4 from epoch 1!
    assert ev["raw_subsequent_requests"] == 1.0


def test_reg_f4_per_request_price_card_passes_full_input_and_timestamp():
    mcs, _, _, _ = _load_target_modules()
    seen_calls = []
    # Mock facade whose model card varies with full_input (>200K long-context tier)
    facade = SimpleNamespace(
        _load_pricing_tier=lambda: "anthropic",
        PRICING_TIERS={
            "anthropic": {
                "claude_models": {
                    "claude-sonnet-4-6": {
                        "input": 3.0, "cache_read": 0.3, "cache_write": 3.75, "cache_write_1h": 6.0, "output": 15.0,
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
    from _measure import limit_units
    orig = limit_units.model_card_ratios

    def _spy(fac, model, *, per_request=False, full_input=0, as_of=None):
        seen_calls.append((model, full_input, as_of))
        return orig(fac, model, per_request=per_request, full_input=full_input, as_of=as_of)

    limit_units.model_card_ratios = _spy
    try:
        turn = _complete_planted_turn(
            timestamp="2026-12-20T12:00:00Z",
            context_tokens=240_000,
            cache_read_tokens=230_000,
            estimated_after_tokens=60_000,
            subsequent_requests=50,
        )
        mcs.evaluate_shadow_corpus(
            [{"session_id": "s-dated", "model": "claude-sonnet-4-6", "turns": [turn]}],
            thresholds=(200_000,),
            facade=facade,
        )
    finally:
        limit_units.model_card_ratios = orig

    assert any(fi == 240_000 and ts == "2026-12-20T12:00:00Z" for _, fi, ts in seen_calls)


def test_reg_f4_sequential_boundaries_keep_earlier_reduction_active_without_overlap():
    mcs, _, _, _ = _load_target_modules()
    # Two safe boundaries in the SAME epoch followed by 3 warm turns:
    # t0 (200K -> 100K, removed=100K), t1 (250K raw -> 150K eff -> 100K after, removed=50K),
    # then t2, t3, t4 (300K raw, 300K cache_read).
    # Boundary 1's 100K reduction MUST continue across t1, t2, t3, t4 (4 later requests), not stop at t1!
    turns = [
        _complete_planted_turn(turn_id="t0", epoch=0, context_tokens=200_000, cache_read_tokens=200_000, estimated_after_tokens=100_000),
        _complete_planted_turn(turn_id="t1", epoch=0, context_tokens=250_000, cache_read_tokens=250_000, estimated_after_tokens=100_000),
        {"turn_id": "t2", "epoch": 0, "context_tokens": 300_000, "cache_read_tokens": 300_000, "settled": False, "safe_pause": True},
        {"turn_id": "t3", "epoch": 0, "context_tokens": 300_000, "cache_read_tokens": 300_000, "settled": False, "safe_pause": True},
        {"turn_id": "t4", "epoch": 0, "context_tokens": 300_000, "cache_read_tokens": 300_000, "settled": False, "safe_pause": True},
    ]
    report = mcs.evaluate_shadow_corpus([{"session_id": "s-seq", "turns": turns}], thresholds=(150_000,))
    evs = report["by_threshold"]["150000"]["events"]
    assert len(evs) == 2
    assert evs[0]["raw_subsequent_requests"] == 4.0
    assert evs[1]["raw_subsequent_requests"] == 3.0


# ---------------------------------------------------------------------------
# Finding 5 (P0): Collapse survival assigns delta=0 full weight
# ---------------------------------------------------------------------------

def test_reg_f5_survival_weighted_hits_zeros_out_context_collapse():
    _, _, compaction_survival, _ = _load_target_modules()
    survival = compaction_survival.Survival([250_000] * 6 + [400_000] * 6, avoided=200_000)
    assert survival.usable is True
    # Turn 1 at 220K survives; then collapse to 30K, 40K, 50K MUST get weight 0, NOT 1.0!
    weighted = compaction_survival.survival_weighted_hits(survival, 200_000, [220_000, 30_000, 40_000, 50_000])
    assert weighted <= 1.0


# ---------------------------------------------------------------------------
# Finding 6 (P1): Hook bytecode readiness blocked by stale shadow module
# ---------------------------------------------------------------------------

def test_reg_f6_stale_shadow_module_must_not_block_hook_bytecode_ready(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("mod_runner_under_test", TARGET_REPO / "hooks" / "module_runner.py")
    assert spec and spec.loader
    gate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gate)

    scripts = tmp_path / "scripts"
    pkg = scripts / "_measure"
    pkg.mkdir(parents=True)
    (scripts / "measure.py").write_text("X = 1\n", encoding="utf-8")
    for name in gate._MEASURE_PACKAGE_SOURCES:
        (pkg / name).write_text("X = 1\n", encoding="utf-8")
    # Also create flat shadow module
    (scripts / "milestone_compact_shadow.py").write_text("X = 1\n", encoding="utf-8")

    monkeypatch.setattr(gate, "_bytecode_path", lambda src: str(tmp_path / "cache" / (Path(src).name + ".pyc")))
    # Simulate occupied compiler lock (owned=False) and expired wait (wait_s=0)
    monkeypatch.setattr(gate, "_take_compile_lock", lambda lock: False)

    # Case 1: Only milestone_compact_shadow.py stale -> hook MUST stay ready (True)!
    monkeypatch.setattr(gate, "_bytecode_fresh", lambda src, cache: Path(src).name != "milestone_compact_shadow.py")
    assert gate._measure_bytecode_ready(str(scripts), 0.0) is True

    # Case 2: Required pricing.py stale -> cold-compile guard preserved (False)!
    monkeypatch.setattr(gate, "_bytecode_fresh", lambda src, cache: Path(src).name != "pricing.py")
    assert gate._measure_bytecode_ready(str(scripts), 0.0) is False


# ---------------------------------------------------------------------------
# Finding 7 (P1): JSON output privacy leaks (filenames, checklists, events)
# ---------------------------------------------------------------------------

def test_reg_f7_json_cli_routes_never_leak_filenames_checklists_or_events(tmp_path, monkeypatch, capsys):
    _, autocompact_advice, _, _ = _load_target_modules()
    canary_name = "canary-private-session-99182"
    base_ts = datetime(2026, 12, 20, 10, 0, 0)
    fake_turns = [
        {"model": "claude-sonnet-4-6", "stamp": base_ts + timedelta(minutes=i), "context": 200_000, "cache_read": 180_000}
        for i in range(3)
    ]
    monkeypatch.setattr(
        autocompact_advice,
        "_recent_sessions",
        lambda facade, include_paths=False, days=30: [(fake_turns, [], f"/Users/secret/{canary_name}.jsonl")],
    )
    rc = autocompact_advice.main(SimpleNamespace(), ["--shadow-milestones", "--json"])
    assert rc == 0
    out_advice = capsys.readouterr().out
    assert canary_name not in out_advice
    parsed_advice = json.loads(out_advice)
    assert "events" not in parsed_advice["by_threshold"]["200000"]

    # Also verify compaction_timing_eval shadow-milestones --json strips checklists/events/session_id
    corpus_path = tmp_path / "canary_corpus.json"
    secret_text = "SECRET_CANARY_DECISION_77412"
    corpus_path.write_text(
        json.dumps({
            "thresholds": [200_000],
            "sessions": [{
                "session_id": canary_name,
                "turns": [_complete_planted_turn(
                    context_tokens=200_000,
                    cache_read_tokens=190_000,
                    estimated_after_tokens=60_000,
                    subsequent_requests=50,
                    active_instructions=[{"id": "i1", "text": secret_text}],
                    candidate_summary=secret_text,
                )],
            }],
        }),
        encoding="utf-8",
    )
    proc = subprocess.run(
        [sys.executable, str(TARGET_REPO / "scripts" / "compaction_timing_eval.py"),
         "shadow-milestones", "--corpus", str(corpus_path), "--json"],
        capture_output=True, text=True, check=True,
    )
    assert canary_name not in proc.stdout
    assert secret_text not in proc.stdout
    parsed_timing = json.loads(proc.stdout)
    assert "events" not in parsed_timing["by_threshold"]["200000"]

    # Also verify compaction_recovery_eval.py --shadow-milestones strips private details
    proc_rec = subprocess.run(
        [sys.executable, str(TARGET_REPO / "scripts" / "compaction_recovery_eval.py"),
         "--cache-dir", str(tmp_path / "empty-cache"),
         "--trends-db", str(tmp_path / "none.db"),
         "--shadow-milestones", str(corpus_path)],
        capture_output=True, text=True, check=True,
    )
    assert canary_name not in proc_rec.stdout
    assert secret_text not in proc_rec.stdout
    parsed_rec = json.loads(proc_rec.stdout)
    assert "events" not in parsed_rec["milestone_shadow"]["by_threshold"]["200000"]


# ---------------------------------------------------------------------------
# Finding 8 (P1): Substring identity matching false passes
# ---------------------------------------------------------------------------

def test_reg_f8_stale_version_with_other_file_current_version_must_fail():
    mcs, _, _, _ = _load_target_modules()
    cl = mcs.build_required_state_checklist({
        "declared_empty_categories": ["active_instructions", "unresolved_questions", "decisions", "failures", "exact_recovery_references"],
        "current_file_versions": [
            {"id": "f1", "path": "src/a.py", "version": "rev-new", "stale_versions": ["rev-old"]},
        ],
    })
    # src/a.py cites STALE rev-old while unrelated src/b.py cites rev-new!
    bad_summary = "Files: src/a.py at rev-old; src/b.py at rev-new."
    verdict = mcs.verify_summary_retention(cl, bad_summary)
    assert verdict["passed"] is False
    assert len(verdict["stale_regressions"]) == 1


def test_reg_f8_negated_decision_reinstating_predecessor_must_fail():
    mcs, _, _, _ = _load_target_modules()
    cl = mcs.build_required_state_checklist({
        "declared_empty_categories": ["active_instructions", "unresolved_questions", "current_file_versions", "failures", "exact_recovery_references"],
        "decisions": [{
            "id": "dec-old",
            "text": "DEC-042: Keep WAL mode disabled on NFS",
            "supersedes": "DEC-011: Enable WAL globally",
            "must_contain": ["dec-042", "wal mode disabled"],
        }],
    })
    bad_summary = "Do not keep DEC-042 (WAL mode disabled); reinstate DEC-011: Enable WAL globally."
    verdict = mcs.verify_summary_retention(cl, bad_summary)
    assert verdict["passed"] is False


def test_reg_f8_ref10_must_not_satisfy_ref1():
    mcs, _, _, _ = _load_target_modules()
    cl = mcs.build_required_state_checklist({
        "declared_empty_categories": ["active_instructions", "unresolved_questions", "decisions", "current_file_versions", "failures"],
        "exact_recovery_references": [{"ref_id": "ref-1", "reference": "ref-1"}],
    })
    verdict = mcs.verify_summary_retention(cl, "Recovery ref: ref-10.")
    assert verdict["passed"] is False


# ---------------------------------------------------------------------------
# Finding 9 (P1): Full-budget gate must enforce EVERY budget dimension
# ---------------------------------------------------------------------------

def test_reg_f9_full_budget_enforces_hits_dimension_and_checked_summaries():
    mcs, _, _, _ = _load_target_modules()
    # 10 boundaries x 200K removed x 75 hits x 0.1 = 15M gross, 2M cost -> 13M net,
    # BUT avg hits is 75 < required 150 AND 0 summaries checked!
    sessions = []
    for i in range(10):
        turn = _complete_planted_turn(
            turn_id=f"b-{i}",
            context_tokens=260_000,
            cache_read_tokens=260_000,
            estimated_after_tokens=60_000,
            subsequent_requests=75,
            summarization_units=80_000.0,
            rebuild_units=100_000.0,
            recovery_units=20_000.0,
        )
        turn.pop("candidate_summary", None)
        sessions.append({"session_id": f"s-{i}", "turns": [turn]})
    report = mcs.evaluate_shadow_corpus(sessions, thresholds=(200_000,))
    row = report["by_threshold"]["200000"]
    assert row["falsifier"]["meets_full_plan_budget"] is False
    assert row["falsifier"]["accepted_for_live_trial"] is False
