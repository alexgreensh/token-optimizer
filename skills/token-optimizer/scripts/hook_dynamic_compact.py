"""Lean PreCompact dynamic-compact-instructions handler (Speed Step 4).

Produces bit-for-bit identical compaction guidance to
``_measure.continuity.dynamic_compact_instructions`` WITHOUT importing
``measure.py`` or triggering the 139-file measurement-engine cold compiler.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Optional

from hook_io import COMPACT_FALLBACK as _STATIC_COMPACT_FALLBACK, read_stdin_hook_input

_DYNAMIC_COMPACT_CAP = 2500
_CHECKPOINT_NAME_RE = re.compile(r"^(?P<sid>.+)-\d{8}-\d{6}(?:-(?P<trigger>[^.]+))?\.md$")

_MODE_PRESERVE_HINTS = {
    "code": "Focus: preserve edited files, their test files, and build output. Drop exploration reads.",
    "debug": "Focus: preserve error messages, stack traces, and the investigated file. Drop unrelated reads.",
    "review": "Focus: preserve file list, findings, and decisions. Drop full file contents (summaries suffice).",
    "infra": "Focus: preserve command outputs and config changes. Drop source code reads.",
    "general": "",
}


def _checkpoints_dir() -> Path:
    try:
        from plugin_env import resolve_plugin_data_dir
        from runtime_env import detect_runtime, runtime_home_for
        data = resolve_plugin_data_dir()
        if data is not None:
            return data / "checkpoints"
        return runtime_home_for(detect_runtime()) / "token-optimizer" / "checkpoints"
    except Exception:
        return Path.home() / ".claude" / "token-optimizer" / "checkpoints"


def _latest_checkpoint_sidecar(session_id: str) -> dict[str, Any]:
    """Read the newest valid checkpoint sidecar for session_id without importing measure."""
    if not session_id:
        return {}
    cp_dir = _checkpoints_dir()
    if not cp_dir.is_dir():
        return {}
    try:
        candidates: list[tuple[float, Path]] = []
        for md in cp_dir.glob(f"{session_id}-*.md"):
            m = _CHECKPOINT_NAME_RE.match(md.name)
            if not m or m.group("sid") != session_id:
                continue
            try:
                candidates.append((md.stat().st_mtime, md))
            except OSError:
                continue
        if not candidates:
            return {}
        candidates.sort(key=lambda item: item[0], reverse=True)
        sidecar = candidates[0][1].with_suffix(".json")
        if sidecar.is_symlink() or not sidecar.is_file():
            return {}
        data = json.loads(sidecar.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _open_work_signals(session_id: str) -> tuple[list[str], set[str], list[str]]:
    texts: list[str] = []
    protected: set[str] = set()
    closed_texts: list[str] = []
    side = _latest_checkpoint_sidecar(session_id)
    ts2 = side.get("task_state")
    ts2 = ts2 if isinstance(ts2, dict) else {}
    if ts2:
        obj = ts2.get("objective") or {}
        if isinstance(obj, dict) and obj.get("text"):
            texts.append(str(obj["text"]))
        for c in ts2.get("user_constraints") or []:
            if isinstance(c, dict) and c.get("text"):
                texts.append(str(c["text"]))
        for r in ts2.get("requirements") or []:
            if not isinstance(r, dict):
                continue
            st = str(r.get("status") or "").lower()
            if st not in ("completed", "done", "complete", "cancelled"):
                texts.append(str(r.get("text") or ""))
            else:
                closed_texts.append(str(r.get("text") or ""))
        for dead in ts2.get("dead_ends") or []:
            if isinstance(dead, dict):
                closed_texts.append(str(dead.get("target") or dead.get("text") or ""))
        na = ts2.get("next_action") or {}
        if isinstance(na, dict) and na.get("text"):
            texts.append(str(na["text"]))
    else:
        for k in ("active_task", "continuation"):
            v = side.get(k)
            if v:
                texts.append(str(v))
    for q in side.get("open_questions") or []:
        texts.append(str(q))
    for d in side.get("decisions") or []:
        texts.append(str(d))
    for mf in side.get("modified_files") or []:
        p = mf.get("path") if isinstance(mf, dict) else mf
        if p:
            protected.add(str(p))
    if side.get("active_plan"):
        protected.add(str(side["active_plan"]))
    return texts, protected, closed_texts


def _build_anchor_state(store: Any, intel_events: list[dict[str, Any]]) -> dict[str, Any]:
    existing_raw = store.get_meta("compact_anchor")
    anchor: dict[str, Any] = {}
    if existing_raw:
        try:
            anchor = json.loads(existing_raw)
        except (ValueError, TypeError):
            anchor = {}

    errors = anchor.get("errors", [])
    for ev in intel_events:
        for line in ev["summary"].split("\n"):
            if line.startswith("ERR:"):
                err = line[:100]
                if err not in errors:
                    errors.append(err)
    anchor["errors"] = errors[-5:]

    decisions = anchor.get("decisions", [])
    try:
        decisions_raw = store.get_meta("session_decisions")
        if decisions_raw:
            stored = json.loads(decisions_raw)
            for d in stored:
                if d not in decisions:
                    decisions.append(d)
    except Exception:
        pass
    anchor["decisions"] = decisions[-5:]

    try:
        store.set_meta("compact_anchor", json.dumps(anchor, ensure_ascii=False))
    except Exception:
        pass
    return anchor


def dynamic_compact_instructions(session_id: Optional[str] = None) -> None:
    """Print session-aware compaction guidance without importing measure.py."""
    try:
        from session_store import SessionStore
    except ImportError:
        print(_STATIC_COMPACT_FALLBACK)
        return

    if not session_id:
        session_id = os.environ.get("CLAUDE_SESSION_ID", "")
    if not session_id:
        print(_STATIC_COMPACT_FALLBACK)
        return

    try:
        store = SessionStore(session_id)
    except Exception:
        print(_STATIC_COMPACT_FALLBACK)
        return

    try:
        from _measure import session_store_spool
        session_store_spool.drain_for_read(store)
        active_files = store.get_recent_file_reads(limit=8, min_read_count=2)
        high_value = store.get_high_value_outputs(min_tokens=500, limit=5)
        intel_events = store.get_intel_events(limit=10)

        if not (active_files or intel_events or high_value):
            print(_STATIC_COMPACT_FALLBACK)
            return

        anchor = _build_anchor_state(store, intel_events)
        mode = store.get_meta("current_mode") or "general"
        mode_hint = _MODE_PRESERVE_HINTS.get(mode, "")

        parts: list[str] = [
            f"COMPACTION GUIDANCE (session-specific, mode={mode}):",
            "Always preserve the specific next step with enough detail to continue without asking.",
        ]
        if mode_hint:
            parts.append(mode_hint)

        decisions = anchor.get("decisions", [])
        if decisions:
            parts.append("")
            parts.append("CRITICAL DECISIONS (preserve verbatim, never summarize away):")
            for d in decisions:
                parts.append(f"  - {d[:120]}")

        errors = anchor.get("errors", [])
        if errors:
            parts.append("")
            parts.append("ACTIVE ERRORS (preserve for debugging continuity):")
            for e in errors:
                parts.append(f"  - {e}")

        req_texts, protected_paths, closed_texts = _open_work_signals(session_id)
        for d in anchor.get("decisions", []):
            req_texts.append(str(d))
        try:
            dec_raw = store.get_meta("session_decisions")
            if dec_raw:
                for d in json.loads(dec_raw):
                    req_texts.append(str(d))
        except Exception:
            pass
        corpus = "\n".join(t for t in req_texts if t).lower()
        closed_corpus = "\n".join(closed_texts).lower()
        try:
            protected_norm = {os.path.normpath(p) for p in protected_paths}
        except Exception:
            protected_norm = set()

        def _mentions_file(fp: str, text: str) -> bool:
            norm = str(fp).replace("\\", "/").lower()
            base = norm.rsplit("/", 1)[-1]
            return bool((norm and norm in text) or (len(base) >= 4 and re.search(
                r"(?<![\w.-])" + re.escape(base) + r"(?![\w.-])", text)))

        def _file_is_protected(fp: str, entry: Optional[dict[str, Any]] = None) -> bool:
            fp_s = str(fp)
            if store.was_file_edited(fp_s):
                return True
            if fp_s in protected_paths:
                return True
            try:
                if os.path.normpath(fp_s) in protected_norm:
                    return True
            except Exception:
                pass
            if _mentions_file(fp, corpus):
                return True
            if _mentions_file(fp, closed_corpus):
                return False
            if entry is not None and int(entry.get("read_count") or 1) >= 2:
                return True
            return False

        home_str = str(Path.home())
        if active_files:
            preserved = [f for f in active_files if _file_is_protected(f["file_path"], f)]
            if preserved:
                parts.append("")
                parts.append("PRESERVE - Open work and repeatedly-read files:")
                for f in preserved:
                    short = f["file_path"].replace(home_str, "~")
                    parts.append(f"  - {short} (read {f['read_count']}x)")

        if intel_events:
            parts.append("")
            parts.append("PRESERVE - Key findings from tool outputs:")
            for ev in intel_events[:5]:
                summary_line = ev["summary"].split("\n")[0][:100]
                parts.append(f"  - {summary_line}")

        if high_value:
            parts.append("")
            parts.append("PRESERVE - High-value tool outputs:")
            for h in high_value:
                cmd = h.get("command_or_path", h.get("tool_name", "?"))
                if cmd and len(cmd) > 60:
                    cmd = cmd[:57] + "..."
                tokens = h["output_tokens_est"]
                parts.append(f"  - {cmd} ({tokens} tokens)")

        drop_candidates: list[tuple[int, str]] = []
        try:
            all_reads = store.get_all_file_entries()
        except Exception:
            all_reads = {}
        for fp, entry in (all_reads or {}).items():
            if not isinstance(entry, dict):
                continue
            tok = int(entry.get("tokens_est") or 0)
            if tok <= 200 or _file_is_protected(fp, entry) or not _mentions_file(fp, closed_corpus):
                continue
            rc = int(entry.get("read_count") or 1)
            short = str(fp).replace(home_str, "~")
            drop_candidates.append((
                -tok,
                f"  - {short} (read {rc}x, ~{tok} tokens) — safe to drop; "
                f"re-read {short} if it turns out to matter",
            ))
        drop_candidates.sort(key=lambda item: (item[0], item[1]))

        if drop_candidates:
            parts.append("")
            parts.append(
                "DROP - Safe to discard (referenced only by closed work; "
                "re-read the path if needed):"
            )
            parts.extend(line for _neg, line in drop_candidates[:5])

        import path_privacy
        text = path_privacy.redacted("\n".join(parts)) or _STATIC_COMPACT_FALLBACK
        if len(text) > _DYNAMIC_COMPACT_CAP:
            text = text[:_DYNAMIC_COMPACT_CAP - 3] + "..."
        print(text)
    except Exception:
        print(_STATIC_COMPACT_FALLBACK)
    finally:
        store.close()


def main(args: Optional[list[str]] = None) -> int:
    """Entry point for ``dynamic-compact-instructions [--quiet] [--session-id ID]``."""
    argv = list(args or ())
    sid: Optional[str] = None
    for i, tok in enumerate(argv):
        if tok == "--session-id" and i + 1 < len(argv):
            sid = argv[i + 1]
    if not sid:
        payload = read_stdin_hook_input(65536)
        if isinstance(payload, dict):
            sid = payload.get("session_id") or None
    dynamic_compact_instructions(session_id=sid)
    return 0
