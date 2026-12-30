"""Canonical measure-free quality scoring equations, MRCR curves, and window detection.

Single source of truth for ResourceHealth (5/7 fill + 2/7 waste with
``_measure/quality_continuity``), SessionEfficiency, rolling-window detectors,
and S/A/B/C/D/F grading. Python 3.9 compatible, stdlib-only.
"""
from __future__ import annotations

import math
import os
import re
import time

import hook_context
from _measure import quality_continuity

_QUALITY_SCORE_VERSION = 3
_RESOURCE_HEALTH_WEIGHTS = {
    "context_fill_degradation": 5 / 7,
    "absolute_waste_tokens": 2 / 7,
}
_SESSION_EFFICIENCY_WEIGHTS = {
    "stale_reads": 0.30,
    "bloated_results": 0.30,
    "decision_density": 0.20,
    "agent_efficiency": 0.20,
}
_STALE_READ_DISTANCE_THRESHOLD = 120

_MRCR_CURVE = [
    (0.0, 98), (0.10, 96), (0.25, 93), (0.50, 88), (0.60, 84),
    (0.70, 80), (0.80, 78), (0.90, 77), (1.00, 76),
]
_OPENAI_GPT55_MRCR_TOKENS = [
    (0, 98), (8_000, 98), (16_000, 96), (32_000, 94), (64_000, 90),
    (128_000, 86), (256_000, 84), (512_000, 81), (1_000_000, 74),
]
_GEMINI_MRCR_TOKENS = [
    (0, 98), (8_000, 97), (32_000, 95), (64_000, 92), (128_000, 85),
    (256_000, 72), (512_000, 50), (1_000_000, 26),
]
_FILL_WARN_THRESHOLDS = [
    (0.85, "CRITICAL", "85% context fill, compact now"),
    (0.75, "WARNING", "75% context fill, consider compacting"),
]


def _int_env(name: str, default: int) -> int:
    try:
        raw = os.environ.get(name, "").strip()
        return int(raw) if raw else default
    except ValueError:
        return default


def _claude_model_window(model: str) -> int:
    m = (model or "").lower()
    if "[1m]" in m or "1m" in m or "opus-4-7" in m or "opus-4.7" in m or "sonnet-5" in m or "haiku-5" in m:
        return 1_000_000
    if "gpt-5" in m or "codex" in m:
        return 272_000
    if "gemini" in m:
        return 1_000_000
    return 200_000


def detect_context_window(ctx: hook_context.HookContext) -> tuple[int, str]:
    if os.environ.get("CLAUDE_CODE_DISABLE_1M_CONTEXT") == "1":
        return 200_000, "env: CLAUDE_CODE_DISABLE_1M_CONTEXT=1 (200K)"
    raw = os.environ.get("TOKEN_OPTIMIZER_CONTEXT_SIZE", "").strip()
    if raw:
        try:
            v = int(raw)
            if v > 0:
                return v, f"env: TOKEN_OPTIMIZER_CONTEXT_SIZE={v}"
        except ValueError:
            pass
    m_env = os.environ.get("CLAUDE_MODEL", "").strip().lower()
    if m_env:
        w = _claude_model_window(m_env)
        return w, f"env: {m_env} ({'1M' if w >= 1_000_000 else '200K'})"
    settings = hook_context.read_json_dict(ctx.SETTINGS_PATH)
    m_cfg = str(settings.get("model") or settings.get("primaryModel") or "").strip().lower()
    if m_cfg:
        w = _claude_model_window(m_cfg)
        return w, f"settings: {m_cfg} ({'1M' if w >= 1_000_000 else '200K'})"
    return 1_000_000, "default (1M)"


def _context_window_for_model_str(model_str: Optional[str]) -> Optional[int]:
    if os.environ.get("CLAUDE_CODE_DISABLE_1M_CONTEXT") == "1":
        return 200_000
    raw = os.environ.get("TOKEN_OPTIMIZER_CONTEXT_SIZE", "").strip()
    if raw:
        try:
            v = int(raw)
            if v > 0:
                return v
        except ValueError:
            pass
    m = (model_str or "").lower().strip()
    if not m:
        return None
    return _claude_model_window(m)


def _interpolate_curve(value: float, curve: list[tuple[float, int]]) -> int:
    value = max(curve[0][0], min(curve[-1][0], value))
    for i in range(len(curve) - 1):
        x0, y0 = curve[i]
        x1, y1 = curve[i + 1]
        if x0 <= value <= x1:
            t = (value - x0) / (x1 - x0) if x1 > x0 else 0.0
            return round(y0 + t * (y1 - y0))
    return curve[-1][1]


# Astra ships as both "gpt-6-astra" and versioned ids like "gpt-6.3-astra".
# A literal substring misses the versioned form and drops it to the Anthropic
# default curve, which is a different scale entirely.
_ASTRA_MODEL_RE = re.compile(r"gpt-6(?:[.\-]\d+)?-astra")


def _estimate_quality_with_curve(fill_pct: float, model: Optional[str], context_window: int) -> tuple[int, str]:
    fill = max(0.0, min(1.0, fill_pct))
    m = str(model or "").lower()
    if "gpt-5.6" in m or "daybreak" in m or m == "gpt-reserve":
        return _interpolate_curve(fill * max(context_window, 1), _OPENAI_GPT55_MRCR_TOKENS), "openai-gpt-5.5-proxy (uncalibrated)"
    if _ASTRA_MODEL_RE.search(m):
        return _interpolate_curve(fill * max(context_window, 1), _OPENAI_GPT55_MRCR_TOKENS), "openai-gpt-5.5-proxy-for-astra (uncalibrated)"
    if "gpt-6" in m:  # Sol, Terra, Luna and later ones: never the Claude curve
        return _interpolate_curve(fill * max(context_window, 1), _OPENAI_GPT55_MRCR_TOKENS), "openai-gpt-5.5-proxy (uncalibrated)"
    if "gemini" in m:
        return _interpolate_curve(fill * max(context_window, 1), _GEMINI_MRCR_TOKENS), "google-gemini"
    if "gpt-5.5" in m:
        return _interpolate_curve(fill * max(context_window, 1), _OPENAI_GPT55_MRCR_TOKENS), "openai-gpt-5.5"
    if "gpt-5" in m or m.startswith("codex"):
        return _interpolate_curve(fill * max(context_window, 1), _OPENAI_GPT55_MRCR_TOKENS), "openai-gpt-5"
    return _interpolate_curve(fill, _MRCR_CURVE), "anthropic-default"


def _degradation_band(fill_pct: float) -> tuple[str, str]:
    if fill_pct < 0.50:
        return "PEAK ZONE", "green"
    if fill_pct < 0.70:
        return "DEGRADATION STARTING", "yellow"
    if fill_pct < 0.80:
        return "QUALITY DROPPING", "orange"
    return "SEVERE", "red"


def score_to_grade(score: int) -> str:
    if score >= 90:
        return "S"
    if score >= 80:
        return "A"
    if score >= 70:
        return "B"
    if score >= 55:
        return "C"
    if score >= 40:
        return "D"
    return "F"


def _detect_stale_reads(reads: list, writes: list) -> dict[str, Any]:
    writes_by_path: dict[str, list[int]] = {}
    for widx, wpath, _ in writes:
        writes_by_path.setdefault(wpath, []).append(widx)
    for lst in writes_by_path.values():
        lst.sort()
    reads_by_path: dict[str, list[int]] = {}
    for ridx, rpath, _ in reads:
        reads_by_path.setdefault(rpath, []).append(ridx)
    for lst in reads_by_path.values():
        lst.sort()

    stale = []
    waste = 0
    for ridx, rpath, _ in reads:
        pw = writes_by_path.get(rpath)
        if not pw:
            continue
        prior = [w for w in pw if w < ridx]
        if prior:
            stale.append((rpath, ridx, prior[-1]))
            waste += 2000
            continue
        later = [w for w in pw if w > ridx]
        if later and (later[0] - ridx) > _STALE_READ_DISTANCE_THRESHOLD:
            if not any(r > ridx for r in reads_by_path.get(rpath, ())):
                stale.append((rpath, ridx, later[0]))
                waste += 1000
    return {"stale_reads": stale, "count": len(stale), "estimated_waste_tokens": waste}


def _detect_bloated_results(tool_results: list, messages: list) -> dict[str, Any]:
    bloated = []
    waste = 0
    for ridx, tid, rsize, _ in tool_results:
        if rsize < 4000:
            continue
        used = False
        for midx, role, _, is_sub in messages:
            if midx > ridx and role == "assistant" and is_sub:
                used = True
                break
            if midx > ridx + 10:
                break
        if not used:
            bloated.append((tid, ridx, rsize))
            waste += int(rsize / 4)
    return {"bloated_results": bloated, "count": len(bloated), "estimated_waste_tokens": waste}


def _detect_duplicates(reminders: list) -> dict[str, Any]:
    seen: set[str] = set()
    dups = 0
    waste = 0
    for _, ch, sz in reminders:
        if ch in seen:
            dups += 1
            waste += int(sz / 4)
        else:
            seen.add(ch)
    return {"duplicates": dups, "estimated_waste_tokens": waste}


def compute_quality_score(
    ctx: hook_context.HookContext,
    st: dict[str, Any],
    *,
    session_id: Optional[str] = None,
    compactions_override: Optional[int] = None,
    unmeasured: bool = False,
    last_measured_score: float = 100.0,
) -> dict[str, Any]:
    """Exact canonical ResourceHealth + SessionEfficiency scorer."""
    rolling = _int_env("TOKEN_OPTIMIZER_QUALITY_WINDOW", 20)
    density_min = _int_env("TOKEN_OPTIMIZER_DENSITY_MIN_MESSAGES", 6)

    messages = st.get("messages") or []
    reads = st.get("reads") or []
    writes = st.get("writes") or []
    tool_results = st.get("tool_results") or []
    reminders = st.get("system_reminders") or []
    dispatches = st.get("agent_dispatches") or []
    compactions = int(compactions_override if compactions_override is not None else st.get("compactions", 0))

    ctx_window, ctx_window_src = detect_context_window(ctx)
    model_name = st.get("model")
    model_win_from_str = _context_window_for_model_str(model_name)
    model_context_window = model_win_from_str or ctx_window
    model_context_window_source = "session data" if model_win_from_str else ctx_window_src
    fill_denominator = model_context_window

    fill_pct: Optional[float] = None
    model_fill: Optional[float] = None
    fill_source: Optional[str] = None
    window_contradicted = False

    live_path = ctx.QUALITY_CACHE_DIR / "live-fill.json"
    if live_path.is_file():
        live = hook_context.read_json_dict(live_path)
        want_sid = hook_context.sanitize_session_id(session_id)
        live_sid = hook_context.sanitize_session_id(str(live.get("session_id") or ""))
        if want_sid != "unknown" and live_sid == want_sid:
            try:
                age = time.time() - float(live.get("timestamp", 0)) / 1000.0
                used = float(live["used_percentage"])
                if math.isfinite(used) and age < 10.0:
                    model_fill = min(1.0, max(0.0, used / 100.0))
                    fill_pct = model_fill
                    fill_source = "host-live"
            except (KeyError, TypeError, ValueError):
                pass

    if fill_pct is None and st.get("context_tokens") is not None and model_context_window > 0:
        try:
            raw_ratio = float(st["context_tokens"]) / float(model_context_window)
            window_contradicted = raw_ratio > 1.0
            model_fill = min(1.0, max(0.0, raw_ratio))
            fill_pct = model_fill
            fill_source = "transcript-tokens"
        except (TypeError, ValueError):
            fill_pct = None

    if fill_pct is None:
        total_chars = int(st.get("total_msg_chars", 0)) + int(st.get("total_result_chars", 0)) + int(st.get("total_reminder_chars", 0))
        if total_chars == 0:
            total_chars = sum(tlen for _, _, tlen, _ in messages) + sum(rsize for _, _, rsize, _ in tool_results) + sum(ssize for _, _, ssize in reminders)
        est_tokens = total_chars / 4.0
        model_fill = min(1.0, est_tokens / ctx_window) if ctx_window > 0 else 0.0
        fill_pct = min(1.0, est_tokens / fill_denominator) if fill_denominator > 0 else 0.0
        fill_source = "char-estimate"

    if model_fill is None:
        model_fill = fill_pct

    fill_quality, curve_name = _estimate_quality_with_curve(model_fill, model_name, model_context_window)
    fill_score = max(0.0, min(100.0, (fill_quality - 76.0) / (98.0 - 76.0) * 100.0))

    stale_data = _detect_stale_reads(reads, writes)
    stale_set = {(rp, ri) for rp, ri, _ in stale_data["stale_reads"]}
    win_reads = reads[-rolling:]
    if win_reads:
        w_stale = sum(1 for ri, rp, _ in win_reads if (rp, ri) in stale_set)
        stale_score = max(0.0, min(100.0, 100.0 - (w_stale / len(win_reads)) * 100.0))
    else:
        stale_score = 100.0

    bloated_data = _detect_bloated_results(tool_results, messages)
    bloated_set = {bi for _, bi, _ in bloated_data["bloated_results"]}
    win_results = tool_results[-rolling:]
    if win_results:
        w_bloat = sum(1 for ri, _, _, _ in win_results if ri in bloated_set)
        bloated_score = max(0.0, min(100.0, 100.0 - (w_bloat / len(win_results)) * 300.0))
    else:
        bloated_score = 100.0

    dup_data = _detect_duplicates(reminders)
    dup_score = max(0.0, min(100.0, 100.0 - dup_data["duplicates"] * 10.0))

    win_msgs = messages[-rolling:]
    substantive = sum(1 for _, _, _, s in win_msgs if s)
    if len(win_msgs) >= density_min:
        density_score = min(100.0, (substantive / len(win_msgs)) * 200.0)
    else:
        density_score = 80.0

    win_disp = dispatches[-rolling:]
    if win_disp:
        tp = sum(p for _, p, _ in win_disp)
        tr = sum(r for _, _, r in win_disp)
        agent_score = min(100.0, (tr / (tp + tr)) * 150.0) if tp > 0 and (tp + tr) > 0 else 80.0
    else:
        agent_score = 80.0

    total_waste = (
        stale_data["estimated_waste_tokens"]
        + bloated_data["estimated_waste_tokens"]
        + dup_data["estimated_waste_tokens"]
    )
    waste_fraction = total_waste / max(model_context_window, 1)
    waste_score = max(0.0, min(100.0, 100.0 - waste_fraction * 1000.0))

    signals = {
        "context_fill_degradation": round(fill_score, 1),
        "stale_reads": round(stale_score, 1),
        "bloated_results": round(bloated_score, 1),
        "duplicates": round(dup_score, 1),
        "decision_density": round(density_score, 1),
        "agent_efficiency": round(agent_score, 1),
        "absolute_waste_tokens": round(waste_score, 1),
    }

    resource_health = sum(signals[k] * _RESOURCE_HEALTH_WEIGHTS[k] for k in _RESOURCE_HEALTH_WEIGHTS)
    session_efficiency = sum(signals[k] * _SESSION_EFFICIENCY_WEIGHTS[k] for k in _SESSION_EFFICIENCY_WEIGHTS)
    band_name, _ = _degradation_band(model_fill)

    multiplier, effective = quality_continuity.continuity(compactions, [])
    base_score = resource_health
    resource_health *= multiplier
    if unmeasured:
        prev_val = float(last_measured_score) if isinstance(last_measured_score, (int, float)) and math.isfinite(last_measured_score) else 100.0
        resource_health = min(max(0.0, prev_val), 100.0 * multiplier)

    rh_rounded = round(resource_health, 1)
    se_rounded = round(session_efficiency, 1)
    rh_grade = score_to_grade(round(resource_health)) if not unmeasured else "?"

    fill_warning = None
    for threshold, level, msg in _FILL_WARN_THRESHOLDS:
        if fill_pct >= threshold:
            fill_warning = {"level": level, "fill_pct": round(fill_pct * 100, 1), "message": msg}
            break

    return {
        "score": rh_rounded,
        "measured": not unmeasured,
        "continuity": multiplier,
        "base_score": round(base_score, 1),
        "effective_compactions": effective,
        "grade": rh_grade,
        "score_version": _QUALITY_SCORE_VERSION,
        "resource_health": rh_rounded,
        "resource_health_grade": rh_grade,
        "session_efficiency": se_rounded,
        "session_efficiency_grade": score_to_grade(round(session_efficiency)),
        "compactions": compactions,
        "signals": signals,
        "fill_warning": fill_warning,
        "tool_calls": int(st.get("tool_calls", 0)),
        "fill_denominator": fill_denominator,
        "compact_window": fill_denominator,
        "compact_window_reduced": False,
        "model_fill_pct": round(model_fill * 100, 1),
        "fill_pct": round(fill_pct * 100, 1),
        "degradation_band": band_name,
        "model_context_window": model_context_window,
        "model_context_window_source": model_context_window_source,
        "context_window_contradicted": window_contradicted,
        "breakdown": {
            "context_fill_degradation": {
                "score": signals["context_fill_degradation"],
                "fill_pct": round(fill_pct * 100, 1),
                "model_fill_pct": round(model_fill * 100, 1),
                "quality_estimate": fill_quality,
                "quality_curve": curve_name,
                "model": model_name or "unknown",
                "model_context_window": model_context_window,
                "model_context_window_source": model_context_window_source,
                "window_contradicted": window_contradicted,
                "fill_source": fill_source,
                "band": band_name,
            },
        },
    }
