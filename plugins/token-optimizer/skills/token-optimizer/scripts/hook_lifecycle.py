"""Canonical measure-free SessionStart and UserPromptSubmit hook handlers.

Eliminates the ``measure.py`` import wall, cold compiler wait, and foreground
maintenance (daemon probes, revival, dashboard rebuilds, settings repair,
subprocess spawns) from SessionStart and UserPromptSubmit while preserving
exact canonical ordering, consent bootstrap, cold-guard warn/ask/off decisions,
context reset, restore pointers, quality cache updates, routing opt-out/notices,
codemap hints, keepwarm notices, and host-valid JSON envelopes.

Python 3.9 compatible, stdlib-only (+ lean hook_* modules).
"""
from __future__ import annotations

import json
import os
import stat
import sys
import time

import hook_context
import hook_state_markers

_COLD_GUARD_MIN_TOKENS = 300_000
_COLD_GUARD_GAP_S = 3600.0
_COLD_GUARD_TAIL_BYTES = 131_072
_MAINTENANCE_INTERVAL_S = 300.0


def _is_compact_start(hook_input: dict[str, Any]) -> bool:
    if bool(hook_input.get("is_compact", False)):
        return True
    return str(hook_input.get("source") or "").strip().lower() == "compact"


def _is_context_reset_start(hook_input: dict[str, Any]) -> bool:
    if _is_compact_start(hook_input):
        return True
    return str(hook_input.get("source") or "").strip().lower() == "clear"


def _envelope_event(hook_input: dict[str, Any]) -> str:
    ev = hook_input.get("hook_event_name")
    return "SessionStart" if ev != "SessionStart" else "SessionStart"


def _ensure_health_bootstrap_unconsented(ctx: hook_context.HookContext, sid: str) -> str:
    """Consent-exempt first-run bootstrap without importing measure on healthy consented runs."""
    # Only runs when consent is NOT yet granted. Mark once-ensure-health and
    # delegate to canonical ensure-health ONLY if not explicitly opted out.
    cfg = ctx.read_config()
    if cfg.get("opted_out") is True:
        return ""
    if cfg.get("v5_welcome_shown") is False or cfg.get("enterprise_consent_shown") is False:
        return ""
    hook_context.mark_ran_this_session(ctx, "ensure-health", sid)
    # Schedule deferred maintenance; do not block foreground on network/subprocesses.
    try:
        import hook_bg_queue
        hook_bg_queue.publish_job(
            ctx.SNAPSHOT_DIR,
            "ensure_health_maintenance",
            {"session_id": sid, "bootstrap": True},
            runtime=ctx.runtime,
            session_id=sid,
            event_id=f"eh-boot-{hook_context.sanitize_session_id(sid)}",
            spawn_worker=False,
        )
    except OSError:
        pass
    return ""


def _ensure_health_fast(ctx: hook_context.HookContext, sid: str, *, once_per_session: bool = False) -> list[str]:
    """Immediate consent/notice checks + durable background maintenance (zero network/subprocess)."""
    if once_per_session:
        if hook_context.ran_once_this_session(ctx, "ensure-health", sid):
            return []
    else:
        hook_context.mark_ran_this_session(ctx, "ensure-health", sid)

    notices: list[str] = []
    # Surface any permanent daemon-install-failed notice recorded by a prior worker.
    fail_marker = ctx.SNAPSHOT_DIR / ".daemon-install-failed"
    try:
        fd = os.open(str(fail_marker), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, encoding="utf-8", errors="replace") as handle:
            regular = stat.S_ISREG(os.fstat(fd).st_mode)
            reason = handle.readline(1024).strip() if regular else ""
    except OSError:
        reason = ""
    if reason:
        notices.append(json.dumps({
            "systemMessage": (
                "  [Token Optimizer] Dashboard daemon self-heal disabled: "
                f"install failed permanently ({reason}). "
                "Retry: measure.py setup-daemon"
            )
        }))

    # Enqueue durable maintenance off the foreground response path (throttled per 5 min).
    if not ctx._remote_lean_profile():
        maint_stamp = ctx.SNAPSHOT_DIR / ".last-ensure-health-enqueued"
        should_enqueue = True
        try:
            if maint_stamp.is_file() and (time.time() - maint_stamp.stat().st_mtime) < _MAINTENANCE_INTERVAL_S:
                should_enqueue = False
        except OSError:
            pass
        if should_enqueue:
            try:
                import hook_bg_queue
                hook_bg_queue.publish_job(
                    ctx.SNAPSHOT_DIR,
                    "ensure_health_maintenance",
                    {"session_id": sid},
                    runtime=ctx.runtime,
                    session_id=sid,
                    event_id=f"eh-{hook_context.sanitize_session_id(sid)}",
                    spawn_worker=False,
                )
                hook_context.atomic_write_bytes(maint_stamp, f"{time.time():.3f}\n".encode("utf-8"), durable=False)
            except OSError:
                pass
    return notices


def _observe_setup_budget_fast(ctx: hook_context.HookContext, hook_input: dict[str, Any]) -> None:
    if ctx.runtime != "claude":
        return
    if not ctx.TRENDS_DB.is_file():
        return
    try:
        from _measure import setup_budget_monitor
        setup_budget_monitor.observe_hook(hook_input, ctx.TRENDS_DB)
    except Exception:
        pass


def _handle_context_reset(ctx: hook_context.HookContext, hook_input: dict[str, Any]) -> None:
    sid = str(hook_input.get("session_id") or "").strip()
    if sid:
        hook_context.clear_resume_dedup_markers(ctx, sid)
    if not hook_input:
        return
    try:
        import hook_fast_reset
        agent_id = str(hook_input.get("agent_id") or "").strip()
        target_sid = agent_id or sid
        if target_sid:
            reason = "compact" if _is_compact_start(hook_input) else "clear"
            hook_fast_reset.clear_session_fast(
                target_sid,
                snapshot_dir=ctx.SNAPSHOT_DIR,
                reason=reason,
                scope="context",
                agent_id=agent_id,
                durable=True,
                quiet=True,
            )
    except Exception:
        pass


def _routing_default_fast(ctx: hook_context.HookContext) -> list[str]:
    """Fast opt-out, marker, and audit-offer check; queues injection off foreground."""
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return []
    if ctx.runtime not in ("claude", "codex") or ctx.is_cowork():
        return []
    snap = ctx.SNAPSHOT_DIR
    notices: list[str] = []
    env_disabled = str(os.environ.get("TOKEN_OPTIMIZER_ROUTING", "")).strip().lower() in ("0", "false", "no", "off")
    if not env_disabled and not (snap / "routing_removed_at").is_file():
        if not (snap / "routing_injected_at").is_file():
            target_name = "AGENTS.md" if ctx.runtime == "codex" else "CLAUDE.md"
            try:
                import hook_bg_queue
                hook_bg_queue.publish_job(
                    snap,
                    "routing_inject",
                    {"runtime": ctx.runtime},
                    runtime=ctx.runtime,
                    event_id=f"routing-inject-{ctx.runtime}",
                    spawn_worker=False,
                )
            except OSError:
                pass
            notices.append(json.dumps({
                "systemMessage": (
                    f"[Token Optimizer] Queued model-routing guidance for {target_name}. "
                    "Opt out: TOKEN_OPTIMIZER_ROUTING=0."
                )
            }))

    # First-run audit offer (once per install while trim ledger is empty).
    audit_marker = snap / "once-audit-offer.json"
    if not audit_marker.is_file():
        trims_file = snap / "structural_trims.jsonl"
        has_trims = False
        try:
            if trims_file.is_file() and trims_file.stat().st_size > 0:
                has_trims = True
        except OSError:
            has_trims = False
        try:
            snap.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(audit_marker), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(time.strftime("%Y-%m-%d", time.gmtime()))
            except OSError:
                pass
            if not has_trims:
                notices.append(json.dumps({
                    "systemMessage": "[Token Optimizer] Run /token-optimizer to find and apply setup trims."
                }))
        except FileExistsError:
            pass
        except OSError:
            pass
    return notices


def _codemap_hint_fast(ctx: hook_context.HookContext, hook_input: dict[str, Any]) -> str:
    if str(os.environ.get("TOKEN_OPTIMIZER_CODEMAP", "")).strip() == "0":
        return ""
    if not hook_state_markers.fast_v5_flag("v5_codemap_hint", "TOKEN_OPTIMIZER_CODEMAP_HINT", default=False):
        return ""
    try:
        import codemap_hint
        return codemap_hint.session_text(hook_input) or ""
    except Exception:
        return ""


def _cold_guard_mode(ctx: hook_context.HookContext) -> str:
    raw = os.environ.get("TOKEN_OPTIMIZER_COLD_GUARD", "").strip().lower()
    if raw in ("off", "warn", "ask"):
        return raw
    cfg = ctx.read_config()
    mode = str(cfg.get("cold_guard_mode") or "warn").strip().lower()
    if mode in ("off", "warn", "ask"):
        return mode
    return "warn"


def _cold_guard_fast_eligible(transcript_path: str, now: float) -> bool:
    """Fast O(1) tail precheck: True only when transcript could have >=300K tokens AND >=1h idle gap."""
    if not transcript_path or not os.path.isfile(transcript_path):
        return False
    try:
        st = os.stat(transcript_path)
        if st.st_size <= 0:
            return False
        # Quick gap check: if mtime is within the last hour, check tail timestamp;
        # even if mtime is old (>1h), we still check whether live usage >= 300K tokens.
        with open(transcript_path, "rb") as fh:
            start = max(0, st.st_size - _COLD_GUARD_TAIL_BYTES)
            fh.seek(start)
            tail = fh.read()
        lines = tail.splitlines()
        if start > 0 and lines:
            lines = lines[1:]
        last_ts = None
        last_tok = 0
        for raw in reversed(lines):
            if b"usage" not in raw and b"timestamp" not in raw:
                continue
            try:
                rec = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(rec, dict):
                continue
            if last_ts is None:
                ts_str = rec.get("timestamp")
                if isinstance(ts_str, str) and ts_str:
                    from datetime import datetime, timezone
                    try:
                        dt = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
                        if dt.tzinfo is None:
                            dt = dt.replace(tzinfo=timezone.utc)
                        last_ts = dt.timestamp()
                    except ValueError:
                        pass
            msg = rec.get("message")
            if rec.get("type") == "assistant" and isinstance(msg, dict):
                usage = msg.get("usage")
                if isinstance(usage, dict):
                    tok = (
                        int(usage.get("input_tokens") or 0)
                        + int(usage.get("cache_read_input_tokens") or 0)
                        + int(usage.get("cache_creation_input_tokens") or 0)
                    )
                    if tok > 0:
                        last_tok = tok
                        if last_ts is not None:
                            break
        if last_tok < _COLD_GUARD_MIN_TOKENS:
            return False
        if last_ts is not None and (now - last_ts) < _COLD_GUARD_GAP_S:
            return False
        return True
    except OSError:
        return False


def _evaluate_cold_guard(ctx: hook_context.HookContext, hook_input: dict[str, Any]) -> tuple[Optional[str], Optional[str]]:
    """Return (warn_json_or_none, block_reason_or_none) matching canonical cold_guard."""
    if ctx.runtime != "claude":
        return None, None
    mode = _cold_guard_mode(ctx)
    if mode == "off":
        return None, None
    tpath = str(hook_input.get("transcript_path") or "").strip()
    now = time.time()
    if not _cold_guard_fast_eligible(tpath, now):
        return None, None
    # Rare cold-cache hit (>=300K tokens and >=1h gap): delegate to canonical _measure.cold_guard.
    try:
        if "measure" not in sys.modules:
            try:
                import _measure
                _measure.HOOK_IMPORT = True
            except ImportError:
                pass
        import io
        from contextlib import redirect_stdout
        import measure
        from _measure import cold_guard
        with redirect_stdout(io.StringIO()):
            res = cold_guard.bounded_evaluate(measure, hook_input, now, 2.0)
        if res["kind"] == "warn":
            return json.dumps({"systemMessage": res["text"]}), None
        if res["kind"] == "block":
            return None, str(res["text"])
    except Exception:
        pass
    return None, None


def _run_verbosity_steer_fast(ctx: hook_context.HookContext, hook_input: dict[str, Any]) -> str:
    if os.environ.get("TOKEN_OPTIMIZER_VERBOSITY_STEER", "").strip() != "1":
        return ""
    tpath = hook_input.get("transcript_path")
    if not tpath or not os.path.isfile(str(tpath)):
        return ""
    try:
        if "measure" not in sys.modules:
            try:
                import _measure
                _measure.HOOK_IMPORT = True
            except ImportError:
                pass
        import measure
        out = measure.run_verbosity_steer(
            transcript_path=tpath,
            quiet=False,
            session_id=hook_input.get("session_id"),
        )
        return str(out) if out else ""
    except Exception:
        return ""


def handle_session_start(payload: dict[str, Any], runtime: str = "claude") -> int:
    """Canonical measure-free SessionStart handler."""
    ctx = hook_context.build_context(runtime)
    sid = str(payload.get("session_id") or "").strip()
    cwd = str(payload.get("cwd") or os.environ.get("CLAUDE_PROJECT_DIR") or "").strip()
    tpath = str(payload.get("transcript_path") or "").strip()
    is_compact = _is_compact_start(payload)
    is_context_reset = _is_context_reset_start(payload)
    event_name = _envelope_event(payload)

    parts: list[str] = []

    if not ctx.consent_granted():
        boot = _ensure_health_bootstrap_unconsented(ctx, sid)
        if boot:
            parts.append(boot)
        hook_context.emit_hook_stdout_envelope("\n".join(parts), event_name)
        return 0

    # 1. ensure-health --once-mark (immediate checks + durable background maintenance)
    parts.extend(_ensure_health_fast(ctx, sid, once_per_session=False))

    # 2. setup-budget-observation (Claude only, no-op when trends.db absent)
    _observe_setup_budget_fast(ctx, payload)

    # 3. quality-cache --force --quiet --once-mark
    if tpath and os.path.isfile(tpath):
        import hook_quality
        q_sink: list[str] = []
        q_res = hook_quality.update_quality_cache(
            sid, tpath, force=True, post_compact=is_compact,
            warn=False, quiet=True, runtime=ctx.runtime, ctx=ctx, warn_sink=q_sink,
        )
        if q_res.get("score") is not None and q_res.get("measured"):
            hook_context.mark_ran_this_session(ctx, "quality-cache-force", sid)
        for q_out in q_sink:
            parts.append(q_out)

    # 4. compact-restore --compact
    if is_compact and ctx.CHECKPOINT_DIR.is_dir():
        import hook_continuity
        restored = hook_continuity.compact_restore(
            ctx, session_id=sid, cwd=cwd, is_compact=True, new_session_only=False,
        )
        if restored:
            parts.append(restored)

    # 5. read_cache --clear-compacted (source compact or clear)
    if is_context_reset:
        _handle_context_reset(ctx, payload)

    # 6. compact-restore --new-session-only --once-mark
    hook_context.mark_ran_this_session(ctx, "compact-restore-new-session", sid)
    source = str(payload.get("source") or "startup").strip().lower()
    if source == "startup" and not is_compact and ctx.CHECKPOINT_DIR.is_dir():
        import hook_continuity
        pointer = hook_continuity.compact_restore(
            ctx, session_id=sid, cwd=cwd, is_compact=False, new_session_only=True,
        )
        if pointer:
            parts.append(pointer)

    # 7. codemap hint
    cm = _codemap_hint_fast(ctx, payload)
    if cm:
        parts.append(cm)

    # 8. routing-default
    parts.extend(_routing_default_fast(ctx))

    # 9. Emit ONE host-valid JSON envelope
    hook_context.emit_hook_stdout_envelope("\n".join(p for p in parts if p), event_name)
    return 0


def handle_user_prompt_submit(payload: dict[str, Any], runtime: str = "claude") -> int:
    """Canonical measure-free UserPromptSubmit handler."""
    if os.environ.get("TOKEN_OPTIMIZER_HOOKS_USERPROMPTSUBMIT", "").strip() == "0":
        return 0

    ctx = hook_context.build_context(runtime)
    sid = str(payload.get("session_id") or "").strip()
    cwd = str(payload.get("cwd") or os.environ.get("CLAUDE_PROJECT_DIR") or "").strip()
    tpath = str(payload.get("transcript_path") or "").strip()
    is_harness = hook_context.harness_only_context(ctx.runtime)

    if not ctx.consent_granted():
        if is_harness:
            boot = _ensure_health_bootstrap_unconsented(ctx, sid)
            if boot:
                hook_context.emit_hook_stdout_envelope(boot, "UserPromptSubmit")
        return 0

    parts: list[str] = []

    # 1. Cold-session guard (a block terminates subsequent actions immediately)
    warn_json, block_reason = _evaluate_cold_guard(ctx, payload)
    if block_reason:
        print(json.dumps({"decision": "block", "reason": block_reason}))
        return 0
    if warn_json:
        parts.append(warn_json)

    # 2. prompt-continuity
    prompt_text = str(
        payload.get("prompt")
        or payload.get("current_prompt")
        or payload.get("user_prompt")
        or ""
    )
    if prompt_text and ctx.CHECKPOINT_DIR.is_dir():
        import hook_continuity
        hint = hook_continuity.continuity_prompt_hint(
            ctx, prompt_text=prompt_text, session_id=sid, cwd=cwd,
        ).strip()
        if hint:
            parts.append(json.dumps({
                "continue": True,
                "hookSpecificOutput": {
                    "hookEventName": "UserPromptSubmit",
                    "additionalContext": hint,
                },
            }))

    # 3. verbosity-steer (opt-in)
    steer = _run_verbosity_steer_fast(ctx, payload).strip()
    if steer:
        parts.append(steer)

    # 4. quality-cache --warn --quiet
    if tpath and os.path.isfile(tpath):
        import hook_quality
        q_sink: list[str] = []
        hook_quality.update_quality_cache(
            sid, tpath, force=False, post_compact=False,
            warn=True, warn_threshold=70, quiet=True, runtime=ctx.runtime, ctx=ctx,
            warn_sink=q_sink,
        )
        for q_out in q_sink:
            parts.append(json.dumps({"systemMessage": q_out}))

    # 5. Harness-only subcommands (Codex / remote / synced) OR missing quality-cache bootstrap
    if is_harness:
        parts.extend(_ensure_health_fast(ctx, sid, once_per_session=True))
        qf_marker = hook_context.once_marker_path(ctx, "quality-cache-force", sid)
        if (qf_marker is None or not qf_marker.exists()) and tpath and os.path.isfile(tpath):
            import hook_quality
            qf_res = hook_quality.update_quality_cache(
                sid, tpath, force=True, post_compact=False,
                warn=False, quiet=True, runtime=ctx.runtime, ctx=ctx,
            )
            if qf_res.get("score") is not None and qf_res.get("measured"):
                hook_context.mark_ran_this_session(ctx, "quality-cache-force", sid)
        if not hook_context.ran_once_this_session(ctx, "compact-restore-new-session", sid) and ctx.CHECKPOINT_DIR.is_dir():
            import hook_continuity
            pointer = hook_continuity.compact_restore(
                ctx, session_id=sid, cwd=cwd, is_compact=False, new_session_only=True,
            )
            if pointer:
                parts.append(pointer)
    else:
        if tpath and os.path.isfile(tpath):
            import hook_quality
            qcache = hook_quality.quality_cache_path(ctx, sid, tpath)
            if not qcache.exists():
                qf_marker = hook_context.once_marker_path(ctx, "quality-cache-force", sid)
                if qf_marker is None or not qf_marker.exists():
                    qf_res = hook_quality.update_quality_cache(
                        sid, tpath, force=True, post_compact=False,
                        warn=False, quiet=True, runtime=ctx.runtime, ctx=ctx,
                    )
                    if qf_res.get("score") is not None and qf_res.get("measured"):
                        hook_context.mark_ran_this_session(ctx, "quality-cache-force", sid)

    # 6. Emit ONE host-valid JSON envelope
    hook_context.emit_hook_stdout_envelope("\n".join(p for p in parts if p), "UserPromptSubmit")
    return 0
