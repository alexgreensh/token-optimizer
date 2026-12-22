#!/usr/bin/env python3
"""Fail-closed R7 hook speed acceptance gate and row verifier.

Computes thresholds from unrounded integer nanoseconds (inclusive: exact
40.000 ms p95, 50.000 ms p99, and 200.000 ms combined PASS; 40.001, 50.001,
and 200.001 ms FAIL). Rejects async overruns, combined overruns, missing or
duplicate sample/event identities, non-finite/negative/zero durations,
unverified effects, fallback activations, invalid host load, truncated
inventories, and missing reboot cohorts. Python 3.9 compatible, stdlib only.
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import sys

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from bench_hook_fixtures_r7 import (  # noqa: E402
    ASYNC_ONLY_CASES,
    EXPECTED_BENCHMARK_CASES,
    MIXED_ASYNC_CASES,
)

_TIMING_FIELDS = (
    "p50_ms", "p95_ms", "max_ms",
    "async_p50_ms", "async_p95_ms", "async_max_ms",
)
_NS_PER_MS = 1_000_000


def _ms_to_ns_exact(ms: float) -> int:
    val = float(ms)
    if not math.isfinite(val) or val <= 0.0:
        raise ValueError(f"invalid non-finite or non-positive ms threshold: {ms!r}")
    return int(round(val * _NS_PER_MS))


def _nearest_rank_ns(values_ns: list[int], pct: float) -> int:
    if not values_ns:
        raise ValueError("empty nanosecond sample set")
    ordered = sorted(values_ns)
    idx = math.ceil(pct * len(ordered)) - 1
    return ordered[max(0, min(idx, len(ordered) - 1))]


def _parse_pos_int_ns(raw, label: str, *, allow_zero: bool = False) -> tuple[int | None, str | None]:
    if isinstance(raw, bool) or raw is None:
        return None, f"missing or boolean {label}: {raw!r}"
    try:
        if isinstance(raw, float):
            if not math.isfinite(raw):
                return None, f"non-finite {label}: {raw!r}"
            if raw < 0 or (not allow_zero and raw <= 0):
                return None, f"invalid non-positive {label}: {raw!r}"
            return int(round(raw)), None
        iv = int(raw)
    except (TypeError, ValueError):
        return None, f"non-numeric {label}: {raw!r}"
    if iv < 0 or (not allow_zero and iv <= 0):
        return None, f"invalid non-positive {label}: {raw!r}"
    return iv, None


def validate_legacy_benchmark_rows(
    rows: list[dict],
    expected_cases: list[tuple[str, str, str]] | tuple[tuple[str, str, str], ...] = EXPECTED_BENCHMARK_CASES,
    sizes=("small", "large"),
    states=("cold", "warm"),
    budget_ms: float | None = None,
    max_event_ms: float | None = 200.0,
) -> tuple[bool, list[str]]:
    """Strict R7 validator for bench_hooks.py rows.

    Fixes R6 false passes:
      - Inclusive threshold: p95 <= budget_ms passes, p95 > budget_ms fails.
      - Gates BOTH blocking p95 AND async p95 against budget_ms.
      - Gates individual and combined (blocking + async) maxima against max_event_ms.
      - Rejects fake zero rows where neither blocking nor async executed.
    """
    failures: list[str] = []
    budget_ns = None
    if budget_ms is not None:
        try:
            budget_ns = _ms_to_ns_exact(budget_ms)
        except ValueError as exc:
            return False, [str(exc)]
    event_ns = None
    if max_event_ms is not None:
        try:
            event_ns = _ms_to_ns_exact(max_event_ms)
        except ValueError as exc:
            return False, [str(exc)]
    if not expected_cases:
        return False, ["expected_cases is empty"]
    if not rows:
        return False, ["benchmark produced zero rows"]

    expected_keys = {
        (rt, ev, tool or "-", sz, st)
        for rt, ev, tool in expected_cases
        for sz in sizes
        for st in states
    }
    counts: dict[tuple[str, str, str, str, str], int] = {}
    for row in rows:
        key = (row["runtime"], row["event"], row["tool"] or "-", row["size"], row["state"])
        counts[key] = counts.get(key, 0) + 1
        vals: dict[str, float] = {}
        row_valid = True
        for field in _TIMING_FIELDS:
            raw = row.get(field)
            if isinstance(raw, bool) or raw is None:
                failures.append(f"invalid timing {field}={raw!r} for {key}")
                row_valid = False
                continue
            try:
                val = float(raw)
            except (TypeError, ValueError):
                failures.append(f"invalid timing {field}={raw!r} for {key}")
                row_valid = False
                continue
            if not math.isfinite(val) or val < 0.0:
                failures.append(f"non-finite or negative timing {field}={val!r} for {key}")
                row_valid = False
                continue
            vals[field] = val
        if not row_valid:
            continue

        if vals["p50_ms"] > vals["p95_ms"] or vals["p95_ms"] > vals["max_ms"]:
            failures.append(
                f"inconsistent blocking timings for {key}: "
                f"p50={vals['p50_ms']} p95={vals['p95_ms']} max={vals['max_ms']}"
            )
        if vals["async_p50_ms"] > vals["async_p95_ms"] or vals["async_p95_ms"] > vals["async_max_ms"]:
            failures.append(
                f"inconsistent async timings for {key}: "
                f"p50={vals['async_p50_ms']} p95={vals['async_p95_ms']} max={vals['async_max_ms']}"
            )
        case_triple = (row["runtime"], row["event"], "" if (row["tool"] in ("-", "")) else row["tool"])
        has_blocking = case_triple not in ASYNC_ONLY_CASES
        has_async = (case_triple in ASYNC_ONLY_CASES) or (case_triple in MIXED_ASYNC_CASES)
        if has_blocking and vals["p50_ms"] <= 0.0 and vals["max_ms"] <= 0.0:
            failures.append(f"fake zero blocking duration for executed hook {key}")
        if has_async and vals["async_p50_ms"] <= 0.0 and vals["async_max_ms"] <= 0.0:
            failures.append(f"fake zero async duration for executed async hook {key}")

        p95_ns = int(round(vals["p95_ms"] * _NS_PER_MS))
        ap95_ns = int(round(vals["async_p95_ms"] * _NS_PER_MS))
        max_ns = int(round(vals["max_ms"] * _NS_PER_MS))
        amax_ns = int(round(vals["async_max_ms"] * _NS_PER_MS))
        if budget_ns is not None:
            if has_blocking and p95_ns > budget_ns:
                failures.append(
                    f"blocking over budget ({budget_ms:.3f}ms): {key} p95={vals['p95_ms']:.3f}ms"
                )
            if (has_async or ap95_ns > 0) and ap95_ns > budget_ns:
                failures.append(
                    f"async over budget ({budget_ms:.3f}ms): {key} async_p95={vals['async_p95_ms']:.3f}ms"
                )
        if event_ns is not None:
            combined_ns = max_ns + amax_ns
            if combined_ns > event_ns:
                failures.append(
                    f"combined max over {max_event_ms:.3f}ms: {key} "
                    f"blocking_max={vals['max_ms']:.3f}ms async_max={vals['async_max_ms']:.3f}ms "
                    f"sum={(combined_ns / _NS_PER_MS):.3f}ms"
                )

    for key in sorted(expected_keys):
        seen = counts.get(key, 0)
        if seen == 0:
            failures.append(f"missing expected benchmark case: {key}")
        elif seen > 1:
            failures.append(f"duplicate benchmark case ({seen}x): {key}")
    for key in sorted(set(counts) - expected_keys):
        failures.append(f"unexpected benchmark case: {key}")
    return (len(failures) == 0), failures


def load_jsonl(path: Path) -> list[dict]:
    records: list[dict] = []
    if not path.is_file():
        raise FileNotFoundError(f"missing jsonl file: {path}")
    for idx, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except ValueError as exc:
            raise ValueError(f"{path}:{idx}: invalid JSON: {exc}") from exc
        if not isinstance(obj, dict):
            raise ValueError(f"{path}:{idx}: expected JSON object")
        records.append(obj)
    return records


def check_r7_records(
    hook_records: list[dict],
    event_records: list[dict],
    *,
    p95_ms: float = 40.0,
    p99_ms: float = 50.0,
    max_event_ms: float = 200.0,
    require_complete: bool = True,
    require_effects: bool = True,
    require_valid_load: bool = True,
    require_parity: bool = True,
    allow_simulated_reboot: bool = False,
    expected_cases: tuple[tuple[str, str, str], ...] = EXPECTED_BENCHMARK_CASES,
    expected_states: tuple[str, ...] = ("install", "upgrade", "reboot", "clear", "warm"),
) -> tuple[bool, list[str], dict]:
    """Fail-closed R7 verification over raw nanosecond hook and event JSONL records."""
    failures: list[str] = []
    try:
        p95_limit_ns = _ms_to_ns_exact(p95_ms)
        p99_limit_ns = _ms_to_ns_exact(p99_ms)
        event_limit_ns = _ms_to_ns_exact(max_event_ms)
    except ValueError as exc:
        return False, [str(exc)], {}

    if not hook_records:
        failures.append("hooks input contains zero records")
    if not event_records:
        failures.append("events input contains zero records")

    seen_sample_ids: set[str] = set()
    # Group samples by (layout, runtime, event, tool, size, state, seed, is_async)
    groups: dict[tuple, list[int]] = {}
    observed_cases: set[tuple[str, str, str]] = set()
    observed_states: set[str] = set()
    real_reboot_seen = False

    for idx, rec in enumerate(hook_records):
        if rec.get("record_type") == "meta":
            if require_valid_load and rec.get("load_valid") is not True:
                failures.append(f"hooks meta[{idx}] invalid host load: {rec.get('load_reason') or rec}")
            continue
        sid = str(rec.get("sample_id") or "").strip()
        if not sid:
            failures.append(f"hook record[{idx}] missing sample_id")
        elif sid in seen_sample_ids:
            failures.append(f"duplicate sample_id: {sid}")
        else:
            seen_sample_ids.add(sid)

        runtime = str(rec.get("runtime") or "").strip()
        event = str(rec.get("event") or "").strip()
        tool = str(rec.get("tool") or "")
        if tool == "-":
            tool = ""
        layout = str(rec.get("layout") or "").strip()
        size = str(rec.get("size") or "").strip()
        state = str(rec.get("state") or "").strip()
        seed = rec.get("seed")
        is_async = bool(rec.get("is_async", False))
        if not (runtime and event and layout and size and state) or seed is None:
            failures.append(f"hook record[{idx}] missing identity fields: {rec}")
            continue

        observed_cases.add((runtime, event, tool))
        observed_states.add(state)
        if state == "reboot" and rec.get("reboot_real") is True:
            real_reboot_seen = True

        dur_ns, err = _parse_pos_int_ns(rec.get("duration_ns"), "duration_ns", allow_zero=False)
        if err:
            failures.append(f"hook {sid or idx}: {err}")
            continue
        assert dur_ns is not None

        if rec.get("timed_out") is True:
            failures.append(f"hook {sid}: timed out")
        if rec.get("returncode", 0) != 0:
            failures.append(f"hook {sid}: nonzero returncode={rec.get('returncode')}")
        if rec.get("stderr_ok", True) is not True:
            failures.append(f"hook {sid}: unexpected stderr failure")
        if rec.get("fallback_activated") is True:
            failures.append(f"hook {sid}: fallback_activated=True (skipped substantive work)")
        if rec.get("worker_required") is True and rec.get("worker_ok") is not True:
            failures.append(f"hook {sid}: required worker did not complete")
        if rec.get("requires_stdout") is True and int(rec.get("stdout_len") or 0) <= 0:
            failures.append(f"hook {sid}: empty stdout where effect output was required")
        if require_effects and rec.get("effect_verified") is not True:
            failures.append(f"hook {sid}: effect_verified={rec.get('effect_verified')!r}")
        if require_valid_load and rec.get("load_valid") is not True:
            failures.append(f"hook {sid}: invalid host load")
        if require_parity and rec.get("parity_ok") is not True:
            failures.append(f"hook {sid}: parity_ok={rec.get('parity_ok')!r}")

        gkey = (layout, runtime, event, tool, size, state, seed, is_async)
        groups.setdefault(gkey, []).append(dur_ns)

        # Any single firing over max_event_ms also violates the combined event ceiling.
        if dur_ns > event_limit_ns:
            failures.append(
                f"hook {sid} single firing {dur_ns / _NS_PER_MS:.3f}ms > {max_event_ms:.3f}ms"
            )

    group_summaries = []
    for gkey, samples_ns in sorted(groups.items()):
        p95_ns = _nearest_rank_ns(samples_ns, 0.95)
        p99_ns = _nearest_rank_ns(samples_ns, 0.99)
        max_ns = max(samples_ns)
        group_summaries.append({
            "key": gkey,
            "n": len(samples_ns),
            "p95_ns": p95_ns,
            "p99_ns": p99_ns,
            "max_ns": max_ns,
        })
        kind = "async" if gkey[-1] else "blocking"
        if p95_ns > p95_limit_ns:
            failures.append(
                f"{kind} group {gkey}: p95={p95_ns / _NS_PER_MS:.3f}ms > {p95_ms:.3f}ms"
            )
        if p99_ns > p99_limit_ns:
            failures.append(
                f"{kind} group {gkey}: p99={p99_ns / _NS_PER_MS:.3f}ms > {p99_ms:.3f}ms"
            )

    seen_event_ids: set[str] = set()
    max_event_observed_ns = 0
    for idx, ev in enumerate(event_records):
        if ev.get("record_type") == "meta":
            if require_valid_load and ev.get("load_valid") is not True:
                failures.append(f"events meta[{idx}] invalid host load: {ev.get('load_reason') or ev}")
            continue
        eid = str(ev.get("event_id") or "").strip()
        if not eid:
            failures.append(f"event record[{idx}] missing event_id")
        elif eid in seen_event_ids:
            failures.append(f"duplicate event_id: {eid}")
        else:
            seen_event_ids.add(eid)

        sum_ns, err = _parse_pos_int_ns(ev.get("sum_ns"), "sum_ns", allow_zero=False)
        if err:
            failures.append(f"event {eid or idx}: {err}")
            continue
        assert sum_ns is not None
        max_event_observed_ns = max(max_event_observed_ns, sum_ns)

        union_ns = None
        if "union_blocked_ns" in ev and ev.get("union_blocked_ns") is not None:
            union_ns, uerr = _parse_pos_int_ns(ev.get("union_blocked_ns"), "union_blocked_ns", allow_zero=False)
            if uerr:
                failures.append(f"event {eid}: {uerr}")
                continue
        if sum_ns > event_limit_ns:
            failures.append(
                f"event {eid} ({ev.get('runtime')}:{ev.get('combo')}): "
                f"sum={sum_ns / _NS_PER_MS:.3f}ms > {max_event_ms:.3f}ms"
            )
        if union_ns is not None and union_ns > event_limit_ns:
            failures.append(
                f"event {eid} ({ev.get('runtime')}:{ev.get('combo')}): "
                f"union_blocked={union_ns / _NS_PER_MS:.3f}ms > {max_event_ms:.3f}ms"
            )
        if require_effects and ev.get("effect_verified") is not True:
            failures.append(f"event {eid}: effect_verified={ev.get('effect_verified')!r}")
        if require_valid_load and ev.get("load_valid") is not True:
            failures.append(f"event {eid}: invalid host load")
        if ev.get("fallback_activated") is True:
            failures.append(f"event {eid}: fallback_activated=True")
        if ev.get("timed_out") is True:
            failures.append(f"event {eid}: timed_out=True")

    if require_complete:
        missing_cases = sorted(set(expected_cases) - observed_cases)
        if missing_cases:
            failures.append(
                f"incomplete registration inventory: missing {len(missing_cases)} case(s), "
                f"first={missing_cases[:5]}"
            )
        missing_states = sorted(set(expected_states) - observed_states)
        if missing_states:
            failures.append(f"missing required cohorts/states: {missing_states}")
        if "reboot" in expected_states and not allow_simulated_reboot and not real_reboot_seen:
            failures.append(
                "missing real reboot cohort (reboot_real=True required for acceptance)"
            )

    summary = {
        "hook_groups": len(group_summaries),
        "hook_samples": len(seen_sample_ids),
        "event_samples": len(seen_event_ids),
        "observed_cases": len(observed_cases),
        "max_event_ms": max_event_observed_ns / _NS_PER_MS,
        "failures_count": len(failures),
    }
    return (len(failures) == 0), failures, summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hooks", type=Path, required=True)
    parser.add_argument("--events", type=Path, required=True)
    parser.add_argument("--p95-ms", type=float, default=40.0)
    parser.add_argument("--p99-ms", type=float, default=50.0)
    parser.add_argument("--max-event-ms", type=float, default=200.0)
    parser.add_argument("--require-complete", action="store_true")
    parser.add_argument("--require-effects", action="store_true")
    parser.add_argument("--require-valid-load", action="store_true")
    parser.add_argument("--require-parity", action="store_true")
    parser.add_argument("--allow-simulated-reboot", action="store_true")
    opts = parser.parse_args(argv)

    try:
        hook_records = load_jsonl(opts.hooks)
        event_records = load_jsonl(opts.events)
    except (OSError, ValueError) as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 1

    ok, failures, summary = check_r7_records(
        hook_records,
        event_records,
        p95_ms=opts.p95_ms,
        p99_ms=opts.p99_ms,
        max_event_ms=opts.max_event_ms,
        require_complete=opts.require_complete,
        require_effects=opts.require_effects,
        require_valid_load=opts.require_valid_load,
        require_parity=opts.require_parity,
        allow_simulated_reboot=opts.allow_simulated_reboot,
    )
    print(json.dumps({"ok": ok, **summary}))
    if not ok:
        for msg in failures[:100]:
            print(f"FAIL: {msg}", file=sys.stderr)
        if len(failures) > 100:
            print(f"FAIL: ... and {len(failures) - 100} more failures", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
