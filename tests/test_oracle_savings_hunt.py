"""Comprehensive synthetic-fixture tests for scripts/oracle_savings_hunt.py.

Covers every required meter section (Sections 1-5 + lever ranking + privacy
self-check + isolated stdlib-only invocation + known-bad controls):
  1. UNKNOWN 42% decomposition into named parts (assistant_text, user_text,
     hook_injected_and_reminders, attachments, images, compaction_summaries,
     serialized_envelopes, other + opaque reasoning telemetry).
  2. Token Optimizer's own context footprint (arrival + carry pricing,
     identical-text repeats, never-acted-on injections by kind, UI-only exclusion).
  3. Large tool results (> 2k tokens): carry duration, exact identifier and
     substring reuse, never-referenced archive-and-pointer ceiling, and
     post-last-use stale tail carry.
  4. Subagent cache economics (--subagents): 5m vs 1h writes, cross-spawn
     prefix reuse, and variable-before-static prompt reordering savings.
  5. History after task boundaries: cwd repo switch, long idle > 60m,
     disjoint topic switch, backref exclusion, and context-threshold breakdown.
  6. Privacy self-check (canaries, secrets, path separators, strict allowlist)
     and isolated `python3 -I -S -B` CLI execution.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import oracle_savings_hunt as osh  # noqa: E402
import oracle_workload_format as fmt  # noqa: E402


def _ts(epoch_s: float) -> str:
    return datetime.fromtimestamp(epoch_s, timezone.utc).isoformat(timespec="seconds")


def _write_jsonl(path: Path, rows: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    return path


def _asst(
    req_id: str,
    ts_s: float,
    *,
    cr: int,
    w1h: int = 0,
    w5m: int = 0,
    fresh: int = 50,
    out: int = 100,
    content: list | str = None,
    cwd: str = "/work/alpha/repo_one",
    model: str = "claude-opus-4-6",
    is_sidechain: bool = False,
) -> dict:
    if content is None:
        content = [{"type": "text", "text": "Acknowledged request cleanly."}]
    usage = {
        "input_tokens": fresh,
        "cache_read_input_tokens": cr,
        "cache_creation_input_tokens": w1h + w5m,
        "cache_creation": {
            "ephemeral_1h_input_tokens": w1h,
            "ephemeral_5m_input_tokens": w5m,
        },
        "output_tokens": out,
    }
    row = {
        "type": "assistant",
        "requestId": req_id,
        "timestamp": _ts(ts_s),
        "cwd": cwd,
        "message": {
            "id": req_id,
            "role": "assistant",
            "model": model,
            "content": content,
            "usage": usage,
        },
    }
    if is_sidechain:
        row["isSidechain"] = True
    return row


def _user(text: str | list, ts_s: float, *, cwd: str = "/work/alpha/repo_one", is_meta: bool = False, is_compact: bool = False) -> dict:
    row = {
        "type": "user",
        "timestamp": _ts(ts_s),
        "cwd": cwd,
        "message": {"role": "user", "content": text},
    }
    if is_meta:
        row["isMeta"] = True
    if is_compact:
        row["isCompactSummary"] = True
    return row


def _tool_result(tool_use_id: str, content: str | list, ts_s: float, *, cwd: str = "/work/alpha/repo_one") -> dict:
    return {
        "type": "user",
        "timestamp": _ts(ts_s),
        "cwd": cwd,
        "message": {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": tool_use_id, "content": content},
            ],
        },
    }


def test_section_1_breaks_unknown_into_named_parts(tmp_path: Path) -> None:
    """Section 1 attributes assistant_text, user_text, hook reminders, attachments, images, compaction summaries."""
    base = 1_760_000_000.0
    big_assistant_text = "Detailed architectural walkthrough paragraph. " * 120
    big_user_text = "Please analyze the authentication flow and middleware behavior. " * 80
    big_attachment_text = "Nested project guideline block about database migrations. " * 70
    big_summary = "Compacted summary of earlier architecture work. " * 60

    rows = [
        {"type": "system", "subtype": "init", "timestamp": _ts(base), "system": "Host base prompt text." * 40},
        {"type": "attachment", "timestamp": _ts(base + 1), "attachment": {"type": "nested_memory", "content": big_attachment_text}},
        {"type": "attachment", "timestamp": _ts(base + 2), "attachment": {"type": "hook_additional_context", "hookEvent": "UserPromptSubmit", "content": "[Token Optimizer] Continuity hint for auth module."}},
        _user(
            [
                {"type": "text", "text": big_user_text + "\n<system-reminder>Host reminder about formatting.</system-reminder>"},
                {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "A" * 80000}},
            ],
            base + 3,
        ),
        _asst("r1", base + 4, cr=10_000, w1h=4_000, content=[
            {"type": "redacted_thinking", "data": "opaque_encrypted_blob_xyz"},
            {"type": "text", "text": big_assistant_text},
        ]),
        _user("Follow up on the diagram above.", base + 10),
        _asst("r2", base + 12, cr=14_000, w1h=500),
        {"type": "system", "subtype": "compact_boundary", "timestamp": _ts(base + 20)},
        _user(big_summary, base + 21, is_compact=True),
        _asst("r3", base + 25, cr=5_000, w1h=1_000),
    ]
    _write_jsonl(tmp_path / "fixture_s1_9101.jsonl", rows)

    report, paths = osh.analyze_savings_hunt(tmp_path)
    s1 = report["section_1_unknown_decomposition"]
    comps = s1["components"]

    # Every newly named part is nonzero and reconciled to measured cache_read.
    assert comps["assistant_text"]["reconciled_tokens"] > 0
    assert comps["user_text"]["reconciled_tokens"] > 0
    assert comps["hook_injected_and_reminders"]["reconciled_tokens"] > 0
    assert comps["attachments"]["reconciled_tokens"] > 0
    assert comps["images"]["reconciled_tokens"] == 1600 * 2  # carried on r1 and r2 before compaction
    assert comps["compaction_summaries"]["reconciled_tokens"] > 0
    assert s1["image_blocks_total"] == 1
    assert s1["opaque_reasoning_telemetry"]["opaque_blocks"] == 1
    assert s1["opaque_reasoning_telemetry"]["opaque_bytes"] == len("opaque_encrypted_blob_xyz")
    assert s1["opaque_reasoning_telemetry"]["invented_tokens"] == 0

    # Exact reconciliation: sum of all reconciled component tokens == total cache_read.
    total_reconciled = sum(comps[k]["reconciled_tokens"] for k in comps)
    assert total_reconciled == report["corpus"]["main_cache_read_tokens"]
    assert s1["unknown_reduction_summary"]["newly_named_tokens"] > 0
    assert s1["unknown_reduction_summary"]["remaining_other_tokens"] < s1["unknown_reduction_summary"]["legacy_unknown_tokens"]

    # Privacy check passes on both JSON and formatted output.
    rendered = json.dumps(report, sort_keys=True)
    fmt.privacy_self_check(rendered, report, paths, allowed_strings=osh.ALLOWED_REPORT_STRINGS, check_short=True)


def test_section_2_to_own_footprint_repeats_and_followthrough(tmp_path: Path) -> None:
    """Section 2 prices TO injections by arrival+carry, flags repeats, and detects acted-on vs unacted."""
    base = 1_760_010_000.0
    repeated_nudge = "[Token Optimizer] Quality dropped to 58. Consider /compact soon."
    acted_hint = "[Token Optimizer] Continuity hint: check billing_ledger_handler in auth_engine.py"

    rows = [
        # UI-only message must NOT be counted as context cost!
        {"type": "attachment", "timestamp": _ts(base), "attachment": {"type": "hook_system_message", "content": "[Token Optimizer] UI banner only"}},
        # Injection 1: continuity hint that IS acted on in turn 2.
        {"type": "attachment", "timestamp": _ts(base + 1), "attachment": {"type": "hook_additional_context", "hookEvent": "UserPromptSubmit", "content": acted_hint}},
        _user("Check auth flow.", base + 2),
        _asst("r1", base + 3, cr=5_000, w1h=1_000, content=[{"type": "text", "text": "Inspecting billing_ledger_handler right now."}]),
        # Injection 2: quality nudge (NEVER acted on — no compact or /clear follows).
        {"type": "attachment", "timestamp": _ts(base + 10), "attachment": {"type": "hook_additional_context", "hookEvent": "UserPromptSubmit", "content": repeated_nudge}},
        _user("Continue task.", base + 11),
        _asst("r2", base + 12, cr=6_000, w1h=500),
        # Injection 3: EXACT REPEAT of injection 2 in same epoch (still never acted on).
        {"type": "attachment", "timestamp": _ts(base + 20), "attachment": {"type": "hook_additional_context", "hookEvent": "UserPromptSubmit", "content": repeated_nudge}},
        _user("Next step.", base + 21),
        _asst("r3", base + 22, cr=7_000, w1h=500),
        _user("One more step.", base + 30),
        _asst("r4", base + 31, cr=8_000, w1h=500),
    ]
    _write_jsonl(tmp_path / "fixture_s2_9102.jsonl", rows)

    report, _ = osh.analyze_savings_hunt(tmp_path)
    s2 = report["section_2_to_own_footprint"]
    own = s2["token_optimizer_own"]

    assert s2["ui_only_system_messages"] == 1
    assert own["injections"] == 3
    assert own["unique_injections"] == 2
    assert own["repeat_injections"] == 1
    assert own["acted_on_count"] == 1
    assert own["never_acted_on_count"] == 2
    assert own["repeat_total_units"] > 0.0
    assert own["never_acted_on_units"] > 0.0
    assert s2["by_kind"]["continuity_hint"]["acted_on_count"] == 1
    assert s2["by_kind"]["quality_or_compact_nudge"]["never_acted_on_count"] == 2
    assert s2["by_kind"]["quality_or_compact_nudge"]["repeat_injections"] == 1


def test_section_3_large_tool_results_never_ref_and_stale_tail(tmp_path: Path) -> None:
    """Section 3 separates never-referenced >2k results from referenced results carried past last use."""
    base = 1_760_020_000.0
    # Construct two > 2,500 token tool results (~9,000 chars each).
    never_ref_body = "\n".join(f"unreferenced_metric_row_{i:04d} = {i * 17} # unique_token_zebra_{i:04d}" for i in range(240))
    used_early_body = "\n".join(f"active_config_entry_{i:04d} = {i * 31} # crucial_symbol_falcon_{i:04d}" for i in range(240))

    rows = [
        _user("Run diagnostics.", base),
        _asst("r1", base + 1, cr=2_000, w1h=1_000, content=[
            {"type": "tool_use", "id": "tu_never", "name": "Bash", "input": {"command": "dump_metrics"}},
            {"type": "tool_use", "id": "tu_used", "name": "Read", "input": {"file_path": "/work/alpha/repo_one/cfg.py"}},
        ]),
        _tool_result("tu_never", never_ref_body, base + 2),
        _tool_result("tu_used", used_early_body, base + 3),
        # Turn r2 references crucial_symbol_falcon_0010 from tu_used, NEVER references tu_never.
        _asst("r2", base + 4, cr=10_000, w1h=6_000, content=[{"type": "text", "text": "Found crucial_symbol_falcon_0010 in cfg.py."}]),
        # Turns r3, r4, r5 carry BOTH results without referencing either!
        _user("Continue with unrelated work.", base + 10),
        _asst("r3", base + 11, cr=16_000, w1h=400, content=[{"type": "text", "text": "Working on unrelated UI layout."}]),
        _user("Keep going.", base + 20),
        _asst("r4", base + 21, cr=16_500, w1h=400, content=[{"type": "text", "text": "Done with UI layout."}]),
        _user("Final check.", base + 30),
        _asst("r5", base + 31, cr=17_000, w1h=400, content=[{"type": "text", "text": "All green."}]),
    ]
    _write_jsonl(tmp_path / "fixture_s3_9103.jsonl", rows)

    report, _ = osh.analyze_savings_hunt(tmp_path)
    s3 = report["section_3_large_tool_results"]

    assert s3["large_results_total"]["calls"] == 2
    assert s3["large_results_total"]["max_turns_carried"] == 3
    assert s3["never_referenced"]["calls"] == 1
    assert s3["never_referenced"]["net_archive_pointer_ceiling_units"] > 0.0
    assert s3["referenced_stale_tail"]["calls"] == 1
    assert s3["referenced_stale_tail"]["median_turns_after_last_use"] == 3.0
    assert s3["referenced_stale_tail"]["stale_tail_carry_units"] > 0.0
    assert s3["by_tool"]["Bash"]["never_referenced_calls"] == 1
    assert s3["by_tool"]["Read"]["never_referenced_calls"] == 0
    assert s3["by_tool"]["Read"]["stale_tail_carry_units"] > 0.0


def test_section_4_subagent_ttl_cross_spawn_and_prompt_reordering(tmp_path: Path) -> None:
    """Section 4 measures 5m vs 1h subagent writes, cross-spawn cold misses, and variable-before-static prompt reordering."""
    base = 1_760_030_000.0
    main_dir = tmp_path / "main"
    sub_dir = tmp_path / "subs"

    # Main session.
    _write_jsonl(main_dir / "fixture_main_9104.jsonl", [
        _user("Orchestrate three parallel reviewers.", base),
        _asst("m1", base + 2, cr=20_000, w1h=2_000),
    ])

    shared_rubric = (
        "SHARED REVIEW RUBRIC AND CODEBASE CONVENTIONS: Always verify state-machine "
        "invariants, crash consistency via fsync and atomic replace, zero path leakage, "
        "and strict Python 3.9 stdlib compatibility across all modules in the repository. "
    ) * 6

    # Three sibling subagents spawned within 2 minutes, each with a UNIQUE header BEFORE the shared rubric!
    # All finish in < 30 seconds -> 100% lossless 1h -> 5m downgrade!
    for idx, target in enumerate(("alpha_target_1", "beta_target_2", "gamma_target_3")):
        t0 = base + 10 + idx * 40
        prompt = f"Task ID {target}: inspect module {target} carefully.\n\n{shared_rubric}"
        _write_jsonl(sub_dir / f"agent-sub910{idx}.jsonl", [
            _user(prompt, t0),
            _asst(f"s{idx}_1", t0 + 2, cr=0, w1h=12_000, out=200, is_sidechain=True),
            _user("Summarize findings.", t0 + 15),
            _asst(f"s{idx}_2", t0 + 18, cr=12_000, w1h=400, out=250, is_sidechain=True),
        ])

    report, paths = osh.analyze_savings_hunt(main_dir, subagents_dir=sub_dir)
    s4 = report["section_4_subagent_economics"]

    assert s4["subagent_sessions"] == 3
    assert s4["subagent_requests"] == 6
    assert s4["ttl_5m_vs_1h"]["lossless_subagents_count"] == 3
    assert s4["ttl_5m_vs_1h"]["subagents_with_5m_to_60m_gap"] == 0
    # 3 * 12,400 = 37,200 1h write tokens * 0.75 = 27,900.0 units saved!
    assert s4["ttl_5m_vs_1h"]["session_gap_all_5m_net_units"] == pytest.approx(37_200 * 0.75, rel=1e-4)

    # Cross-spawn reuse: 3 spawns started cold, 2 of them within 5m of prior sibling.
    cs = s4["cross_spawn_prefix_reuse"]
    assert cs["spawns_starting_cold"] == 3
    assert cs["cold_spawns_within_5m_of_sibling"] == 2
    assert cs["cold_spawns_within_1h_of_sibling"] == 2
    assert cs["cold_spawn_prefix_miss_units_within_1h"] > 0.0

    # Prompt ordering: variable header before shared rubric -> 2 follower spawns savable!
    po = s4["prompt_ordering_prefix_sharing"]
    assert po["clusters_with_multiple_spawns"] == 1
    assert po["clusters_with_variable_before_static"] == 1
    assert po["reorderable_shared_blocks_count"] >= 1
    assert po["reorder_savable_units"] > 0.0

    # Privacy check passes across main + subagent paths.
    fmt.privacy_self_check(json.dumps(report, sort_keys=True), report, paths, allowed_strings=osh.ALLOWED_REPORT_STRINGS, check_short=True)


def test_section_5_task_boundaries_idle_cwd_and_backref_guard(tmp_path: Path) -> None:
    """Section 5 detects long_idle_gt_60m and cwd_repo_switch, prices droppable carry+rewrite, excludes backrefs."""
    base = 1_760_040_000.0
    # Session A: 140K context, > 60m idle gap, then 10 turns on a new file with ZERO back-reference.
    rows_a = [
        _user("Work on billing_core.py in repo_one.", base, cwd="/work/u/repo_one"),
        _asst("a1", base + 5, cr=135_000, w1h=5_000, cwd="/work/u/repo_one"),
        # 2 hours idle -> 1h cache expired, cold rebuild of 140K!
        _user("Switch to clean_task_two.py now.", base + 7200, cwd="/work/u/repo_one"),
        _asst("a2", base + 7205, cr=0, w1h=142_000, cwd="/work/u/repo_one"),
    ]
    for k in range(3, 12):
        rows_a.append(_user(f"Continue step {k} on clean_task_two.py", base + 7200 + k * 20, cwd="/work/u/repo_one"))
        rows_a.append(_asst(f"a{k}", base + 7205 + k * 20, cr=142_000 + k * 200, w1h=200, cwd="/work/u/repo_one"))
    _write_jsonl(tmp_path / "fixture_s5a_9105.jsonl", rows_a)

    # Session B: cwd repo switch at 120K context, with a post-boundary back-reference (must be excluded from zero_loss!).
    rows_b = [
        _user("Edit src/shared_file.py in repo_one.", base, cwd="/work/u/repo_one"),
        _asst("b1", base + 5, cr=118_000, w1h=2_000, cwd="/work/u/repo_one"),
        _user("Now in repo_two, also check src/shared_file.py.", base + 60, cwd="/work/u/repo_two"),
        _asst("b2", base + 65, cr=120_000, w1h=2_000, cwd="/work/u/repo_two"),
        _user("Wrap up repo_two.", base + 90, cwd="/work/u/repo_two"),
        _asst("b3", base + 95, cr=122_000, w1h=200, cwd="/work/u/repo_two"),
    ]
    _write_jsonl(tmp_path / "fixture_s5b_9106.jsonl", rows_b)

    report, _ = osh.analyze_savings_hunt(tmp_path)
    s5 = report["section_5_task_boundaries"]

    assert s5["all_detected_boundaries"] == 2
    assert s5["zero_loss_clean_boundaries"] == 1
    assert s5["boundaries_with_backref"] == 1
    assert s5["by_boundary_type"]["long_idle_gt_60m"]["zero_loss_boundaries"] == 1
    assert s5["by_boundary_type"]["cwd_repo_switch"]["backref_boundaries"] == 1
    assert s5["by_context_threshold"]["ge_100k"]["zero_loss_boundaries"] == 1
    assert s5["by_context_threshold"]["ge_300k"]["zero_loss_boundaries"] == 0
    assert s5["zero_loss_net_units"] > 200_000.0
    assert report["oracle_ceiling"]["top_existing_hook_lever"] == "task_boundary_clean_restart"


def test_cli_isolated_stdlib_and_privacy_canary_guard(tmp_path: Path) -> None:
    """Isolated `python3 -I -S -B` CLI succeeds on synthetic data and leaks zero secrets/paths."""
    base = 1_760_050_000.0
    canary_secret = "SUPER_SECRET_CANARY_TOKEN_XYZZY_9876543210"
    canary_stem = "canary_file_stem_8842"
    _write_jsonl(tmp_path / f"{canary_stem}.jsonl", [
        _user(f"Please never leak {canary_secret} from /private/secret/vault.env", base),
        _asst("c1", base + 2, cr=4_000, w1h=1_000, content=[{"type": "text", "text": f"Saw {canary_secret}"}]),
    ])

    for extra_args in (["--aggregates-only"], ["--aggregates-only", "--json"]):
        proc = subprocess.run(
            [sys.executable, "-I", "-S", "-B", str(SCRIPTS_DIR / "oracle_savings_hunt.py"), str(tmp_path), *extra_args],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert proc.returncode == 0, proc.stderr
        assert canary_secret not in proc.stdout
        assert canary_stem not in proc.stdout
        assert "/" not in proc.stdout
        assert "\\" not in proc.stdout
        if "--json" in extra_args:
            parsed = json.loads(proc.stdout)
            assert parsed["aggregates_only"] is True
            assert parsed["privacy_self_check"] == "passed"


def test_known_bad_privacy_leak_fails_self_check(tmp_path: Path) -> None:
    """Known-bad control: injecting a non-allowlisted string or path separator fails privacy_self_check."""
    p = tmp_path / "fixture_kb_9109.jsonl"
    _write_jsonl(p, [
        _user("Check privacy check.", 1_760_060_000.0),
        _asst("k1", 1_760_060_005.0, cr=2_000, w1h=500),
    ])
    report, paths = osh.analyze_savings_hunt(tmp_path)
    tampered = dict(report)
    tampered["leaked_field"] = "secret_user_string"
    with pytest.raises(fmt.PrivacyCheckError):
        fmt.privacy_self_check(
            json.dumps(tampered),
            tampered,
            paths,
            allowed_strings=osh.ALLOWED_REPORT_STRINGS,
            check_short=True,
        )


def test_tool_result_image_separated_and_topic_switch_detected(tmp_path: Path) -> None:
    """Images inside tool_results price at vision tokens (not base64 chars), and disjoint topic switches trigger Section 5."""
    base = 1_760_070_000.0
    rows = [
        _user("Inspect checkout_payment_stripe.py and invoice_ledger_engine.py.", base),
        _asst("t1", base + 2, cr=40_000, w1h=2_000, content=[
            {"type": "tool_use", "id": "tu_img", "name": "Read", "input": {"file_path": "/work/alpha/repo_one/ui.png"}},
        ]),
        _tool_result("tu_img", [
            {"type": "text", "text": "Rendered preview [Full result archived (10,000 chars). Run: measure.py expand key_abc123]"},
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "B" * 90_000}},
        ], base + 3),
        _asst("t2", base + 5, cr=44_000, w1h=1_000, content=[
            {"type": "tool_use", "id": "tu_exp", "name": "Bash", "input": {"command": "python3 measure.py expand key_abc123"}},
        ]),
        _tool_result("tu_exp", "Expanded checkout_payment_stripe.py invoice_ledger_engine.py", base + 6),
        _asst("t3", base + 8, cr=46_000, w1h=500, content=[{"type": "text", "text": "Done with checkout_payment_stripe.py."}]),
        # Disjoint topic switch on completely different files & symbols without compaction!
        _user("Now let us build kubernetes_helm_chart.yaml and prometheus_alert_rules.yml from scratch.", base + 40),
        _asst("t4", base + 45, cr=47_000, w1h=800, content=[{"type": "text", "text": "Creating kubernetes_helm_chart.yaml and prometheus_alert_rules.yml."}]),
        _user("Add grafana_dashboard_panel.json for prometheus_alert_rules.yml.", base + 60),
        _asst("t5", base + 65, cr=48_000, w1h=500, content=[{"type": "text", "text": "Added grafana_dashboard_panel.json."}]),
    ]
    _write_jsonl(tmp_path / "fixture_edge_9110.jsonl", rows)

    report, paths = osh.analyze_savings_hunt(tmp_path)
    s1 = report["section_1_unknown_decomposition"]
    s2 = report["section_2_to_own_footprint"]
    s5 = report["section_5_task_boundaries"]

    # Image in tool_result counted as 1 image block, NOT ~27,000 base64 text tokens!
    assert s1["image_blocks_total"] == 1
    assert s1["components"]["tool_results"]["raw_carried_tokens"] < 2_000
    # Archive pointer was acted on via `measure.py expand key_abc123`.
    assert s2["by_kind"]["archive_pointer"]["acted_on_count"] == 1
    # Topic switch detected cleanly with zero backref.
    assert s5["by_boundary_type"]["topic_switch_disjoint_files"]["zero_loss_boundaries"] == 1
    fmt.privacy_self_check(json.dumps(report, sort_keys=True), report, paths, allowed_strings=osh.ALLOWED_REPORT_STRINGS, check_short=True)


def test_subagent_5m_to_60m_gap_debits_lost_hit(tmp_path: Path) -> None:
    """Known-bad / falsifier control: a subagent with a 20m gap debits the lost 5m cache hit."""
    base = 1_760_080_000.0
    main_dir = tmp_path / "m"
    sub_dir = tmp_path / "s"
    _write_jsonl(main_dir / "fixture_m_9111.jsonl", [
        _user("Main session.", base),
        _asst("m1", base + 2, cr=10_000, w1h=1_000),
    ])
    _write_jsonl(sub_dir / "agent-gap9111.jsonl", [
        _user("Long paused subagent.", base + 5),
        _asst("sg1", base + 10, cr=0, w1h=10_000, is_sidechain=True),
        # 20-minute gap (1200s): 5m TTL would lose this 10,000-token cache read!
        _user("Resume after 20 min.", base + 1210),
        _asst("sg2", base + 1215, cr=10_000, w1h=500, is_sidechain=True),
    ])
    report, _ = osh.analyze_savings_hunt(main_dir, subagents_dir=sub_dir)
    t4 = report["section_4_subagent_economics"]["ttl_5m_vs_1h"]
    assert t4["subagents_with_5m_to_60m_gap"] == 1
    assert t4["lossless_subagents_count"] == 0
    # Gross saving = 10,500 * 0.75 = 7,875; lost hit debit = 10,000 * 1.15 = 11,500 -> net = -3,625!
    assert t4["session_gap_all_5m_lost_hit_units"] == pytest.approx(10_000 * 1.15, rel=1e-4)
    assert t4["session_gap_all_5m_net_units"] == pytest.approx(10_500 * 0.75 - 10_000 * 1.15, rel=1e-4)

