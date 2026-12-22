#!/usr/bin/env python3
"""Lossless, byte-stable lean post-compaction restore (hook hot path).

Targets `post_compaction_unlogged_restore` (3.19% of bill, 1.60% zero-loss ceiling)
and Token Optimizer's own post-compaction restore emissions:
  1. Reads a bounded O(1) tail (<=128 KB, <0.5 ms) of the session's confined
     transcript after the latest `compact_boundary` to discover what the host
     already restored (`isCompactSummary` text + `file_post_compact` paths).
  2. Deduplicates TO's checkpoint restore against host-restored facts/files,
     caps and summarizes stale/completed sections (`[x]` requirements, passed
     checks, resolved errors, completed agents, raw archive IDs, redundant
     continuation, old reads), and keeps active task, direction, next action,
     constraints, open requirements, decisions, modified files, open questions,
     failed checks, and unresolved errors verbatim.
  3. Emits a canonical, byte-stable layout (fixed section order, normalized
     newlines/whitespace, deterministic dedup) for prompt-cache stability.
  4. Tracks an explicit per-session state machine off SQLite on the hot path
     (`SNAPSHOT_DIR/postcompact-restore/<sha256>.json`, atomic temp+fsync+replace+
     dir-fsync, single-writer lock, monotonic generation, zero raw text persisted).
     Off-hot-path savings resolution lives in `postcompact_savings.py`.

Explicit state machine (SNAPSHOT_DIR/postcompact-restore/<sha256>.json):
  States:
    ABSENT, RESTORED_LEAN, RESTORED_PASSTHROUGH,
    RESOLVED_MEASURED, RESOLVED_ESTIMATED, RESOLVED_ZERO_DELTA, FAILED_CLOSED.
  Allowed transitions:
    ABSENT               -> RESTORED_LEAN | RESTORED_PASSTHROUGH | FAILED_CLOSED
    RESTORED_LEAN        -> RESTORED_LEAN | RESOLVED_MEASURED | RESOLVED_ESTIMATED | RESOLVED_ZERO_DELTA | FAILED_CLOSED
    RESTORED_PASSTHROUGH -> RESTORED_LEAN | RESTORED_PASSTHROUGH | FAILED_CLOSED
    RESOLVED_*           -> RESTORED_LEAN | RESTORED_PASSTHROUGH | FAILED_CLOSED
    FAILED_CLOSED        -> RESTORED_LEAN | RESTORED_PASSTHROUGH

Pure Python 3.9 stdlib only. Zero SQLite imports on the hot path.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
from typing import Any, Mapping, Optional, Sequence

from postcompact_reread import _atomic_write_json

LABEL = "Lean post-compact restore"
PILOT_LABEL = "Lean post-compact restore"
EVENT_TYPE = "postcompact_restore_lean"
SUMMARY_KEY = "postcompact_restore_savings"
ORIGIN = "postcompact_restore"
CONFIG_MODE_KEY = "postcompact_lean_mode"
ENV_MODE_KEY = "TOKEN_OPTIMIZER_POSTCOMPACT_LEAN"
MODES = ("on", "off")
NOT_MEASURED = "not measured yet"

STATE_ABSENT = "ABSENT"
STATE_RESTORED_LEAN = "RESTORED_LEAN"
STATE_RESTORED_PASSTHROUGH = "RESTORED_PASSTHROUGH"
STATE_RESOLVED_MEASURED = "RESOLVED_MEASURED"
STATE_RESOLVED_ESTIMATED = "RESOLVED_ESTIMATED"
STATE_RESOLVED_ZERO_DELTA = "RESOLVED_ZERO_DELTA"
STATE_FAILED_CLOSED = "FAILED_CLOSED"

RESOLVED_STATES = frozenset({
    STATE_RESOLVED_MEASURED,
    STATE_RESOLVED_ESTIMATED,
    STATE_RESOLVED_ZERO_DELTA,
})
VALID_STATES = frozenset({
    STATE_ABSENT,
    STATE_RESTORED_LEAN,
    STATE_RESTORED_PASSTHROUGH,
    STATE_FAILED_CLOSED,
    *RESOLVED_STATES,
})
ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    STATE_ABSENT: frozenset({STATE_RESTORED_LEAN, STATE_RESTORED_PASSTHROUGH, STATE_FAILED_CLOSED}),
    STATE_RESTORED_LEAN: frozenset({
        STATE_RESTORED_LEAN, STATE_RESOLVED_MEASURED, STATE_RESOLVED_ESTIMATED,
        STATE_RESOLVED_ZERO_DELTA, STATE_FAILED_CLOSED,
    }),
    STATE_RESTORED_PASSTHROUGH: frozenset({
        STATE_RESTORED_LEAN, STATE_RESTORED_PASSTHROUGH, STATE_FAILED_CLOSED,
    }),
    STATE_RESOLVED_MEASURED: frozenset({STATE_RESTORED_LEAN, STATE_RESTORED_PASSTHROUGH, STATE_FAILED_CLOSED}),
    STATE_RESOLVED_ESTIMATED: frozenset({STATE_RESTORED_LEAN, STATE_RESTORED_PASSTHROUGH, STATE_FAILED_CLOSED}),
    STATE_RESOLVED_ZERO_DELTA: frozenset({STATE_RESTORED_LEAN, STATE_RESTORED_PASSTHROUGH, STATE_FAILED_CLOSED}),
    STATE_FAILED_CLOSED: frozenset({STATE_RESTORED_LEAN, STATE_RESTORED_PASSTHROUGH}),
}

STATE_DIR_NAME = "postcompact-restore"
_TAIL_READ_BYTES = 131_072
_MAX_OPEN_QUESTIONS = 6
_MAX_RECENT_READS = 4
_MAX_VERIFIED_FACTS = 6
_MAX_DEAD_ENDS = 4
_MAX_ASSUMPTIONS = 4
_MAX_EARLIER_ITEMS = 4
_MAX_EARLIER_CHARS = 600
_MAX_CONTINUATION_CHARS = 300
_MIN_HOST_DEDUP_CHARS = 24
_EMIT_CAPS = (800, 4000, 1500)  # pinned, body, earlier: continuity.compact_restore cuts here in both modes

CANONICAL_SECTION_ORDER: tuple[str, ...] = (
    "Current direction", "Active Task", "User Constraints", "Requirements",
    "Modified Files", "Key Decisions", "Open Questions", "Active Plan",
    "Error Context", "Checks Run", "Dead Ends", "Verified Facts",
    "Assumptions", "Agent State", "Recently Read", "Archived Tool Results",
    "Continuation",
)
_CANONICAL_RANK: dict[str, int] = {t.lower(): i for i, t in enumerate(CANONICAL_SECTION_ORDER)}

_PASSED_CHECK_RE = re.compile(r":\s*(?:completed|passed|pass|ok|succeeded)\s*$", re.IGNORECASE)
_FAILED_CHECK_RE = re.compile(r":\s*(?:failed|fail|error|timeout|nonzero|crashed)\b", re.IGNORECASE)
# The status the host recorded, at the end of the line. Never the description:
# "Export completed orders" is a running agent's job, not its state.
_DONE_AGENT_RE = re.compile(r"\[finished\]\s*$")
_ARCHIVE_ID_RE = re.compile(r"\bexpand\s+([A-Za-z0-9_.:-]{4,128})\b")
_PATH_TOKEN_RE = re.compile(r"(?:[A-Za-z]:\\|/|~/|\./)[^\s\"'<>|,;()]{3,200}")
_HOST_FILE_ATT_TYPES = frozenset({"compact_file_reference", "post_compact_file", "restored_file"})


class InvalidTransitionError(ValueError):
    """Raised when a post-compact restore state transition violates the state machine."""


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _estimate_tokens(text: str) -> int:
    if not text:
        return 0
    try:
        from token_estimate import estimate_host_billed_tokens
        return int(estimate_host_billed_tokens(text))
    except Exception:
        non_ascii = sum(1 for ch in text if ord(ch) > 127)
        return max(1, int(math.ceil((len(text) - non_ascii) / 3.3 + non_ascii)))


def _emitted_tokens(pinned: str, body: str, merged: str) -> int:
    """Tokens the hook really prints: text past the caps never reached the model in either mode."""
    return sum(_estimate_tokens((t or "").strip()[:cap]) for t, cap in zip((pinned, body, merged), _EMIT_CAPS))


def _norm_text(text: str) -> str:
    return " ".join(str(text or "").strip().lower().split())


def _norm_path(path: str) -> str:
    p = str(path or "").strip().replace("\\", "/")
    return (p[2:] if p.startswith("~/") else p).lower()


def _strip_bullet(line: str) -> str:
    s = line.strip()
    return s[2:].strip() if s.startswith(("- ", "* ", "• ")) else s


def _extract_path_from_bullet(line: str) -> str:
    s = re.sub(r"\s+\[[^\]]+\]\s*$", "", _strip_bullet(line))
    return re.sub(r"\s+\([^)]+\)\s*$", "", s).strip()


def resolved_mode(config_flag: Any = None, env: Optional[Mapping[str, str]] = None) -> str:
    """Resolve lean post-compact restore mode ('on' by default; explicit opt-out supported)."""
    source = os.environ if env is None else env
    raw_env = source.get(ENV_MODE_KEY)
    if raw_env is not None and str(raw_env).strip():
        low = str(raw_env).strip().lower()
        if low in ("0", "false", "off", "no", "disabled"):
            return "off"
        if low in ("1", "true", "on", "yes", "enabled"):
            return "on"
    if isinstance(config_flag, bool):
        return "on" if config_flag else "off"
    if isinstance(config_flag, str) and config_flag.strip():
        low = config_flag.strip().lower()
        if low in ("0", "false", "off", "no", "disabled"):
            return "off"
        if low in ("1", "true", "on", "yes", "enabled"):
            return "on"
    return "on"


def _extract_content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for blk in content:
            if isinstance(blk, str):
                parts.append(blk)
            elif isinstance(blk, dict):
                txt = blk.get("text") or blk.get("content")
                if isinstance(txt, str):
                    parts.append(txt)
        return "\n".join(parts)
    if isinstance(content, dict):
        return _extract_content_text(content.get("content") or content.get("text") or "")
    return ""


def extract_host_postcompact_context(
    transcript_path: Optional[Any],
    *,
    max_bytes: int = _TAIL_READ_BYTES,
) -> dict[str, Any]:
    """O(1) bounded tail read of a confined transcript for the latest compaction epoch."""
    empty: dict[str, Any] = {
        "boundary_key": "", "boundary_ts": "", "host_summary": "",
        "host_restored_files": frozenset(), "model": "",
    }
    if not transcript_path:
        return empty
    try:
        p = Path(transcript_path)
        if p.is_symlink() or not p.is_file():
            return empty
        size = p.stat().st_size
        if size <= 0:
            return empty
        with p.open("rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
                fh.readline()
            raw_lines = fh.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return empty

    records: list[dict[str, Any]] = []
    for line in raw_lines:
        s = line.strip()
        if not s or not s.startswith("{"):
            continue
        try:
            rec = json.loads(s)
        except ValueError:
            continue
        if isinstance(rec, dict):
            records.append(rec)
    if not records:
        return empty

    last_boundary_idx = -1
    last_model = ""
    for idx, rec in enumerate(records):
        rtype = rec.get("type")
        if rtype == "system" and rec.get("subtype") == "compact_boundary":
            last_boundary_idx = idx
        elif rtype == "assistant" and isinstance(rec.get("message"), dict):
            m = rec["message"].get("model")
            if isinstance(m, str) and m.strip():
                last_model = m.strip()
    # The host writes compact_boundary AFTER SessionStart hooks run. A boundary with assistant
    # turns behind it is an earlier compaction, whose summary has already left the context.
    if last_boundary_idx < 0 or any(r.get("type") == "assistant" for r in records[last_boundary_idx + 1:]):
        return dict(empty, model=last_model)

    brec = records[last_boundary_idx]
    b_uuid = str(brec.get("uuid") or "").strip()
    b_ts = str(brec.get("timestamp") or "").strip()
    boundary_key = _sha256_hex(f"compact_boundary:{b_uuid or b_ts or f'sz:{size}'}")[:16]

    summaries: list[str] = []
    restored_files: set[str] = set()
    for rec in records[last_boundary_idx + 1:]:
        rtype = rec.get("type")
        if rtype == "user" and isinstance(rec.get("message"), dict):
            txt = _extract_content_text(rec["message"].get("content"))
            if txt.strip() and (
                bool(rec.get("isCompactSummary"))
                or "This session is being continued from a previous conversation" in txt[:220]
            ):
                summaries.append(txt.strip())
        elif rtype == "attachment" and isinstance(rec.get("attachment"), dict):
            att = rec["attachment"]
            if str(att.get("type") or "").strip().lower() in _HOST_FILE_ATT_TYPES:
                for key in ("file_path", "path", "filename"):
                    val = att.get(key)
                    if isinstance(val, str) and val.strip():
                        restored_files.add(_norm_path(val))
                txt = _extract_content_text(att.get("content") or att.get("text") or "")
                for match in _PATH_TOKEN_RE.findall(txt):
                    restored_files.add(_norm_path(match))
        elif rtype == "assistant" and isinstance(rec.get("message"), dict):
            m = rec["message"].get("model")
            if isinstance(m, str) and m.strip():
                last_model = m.strip()

    return {
        "boundary_key": boundary_key, "boundary_ts": b_ts,
        "host_summary": "\n".join(summaries),
        "host_restored_files": frozenset(restored_files), "model": last_model,
    }


def _split_markdown_sections(body: str) -> tuple[list[str], list[tuple[str, list[str]]]]:
    preamble: list[str] = []
    sections: list[tuple[str, list[str]]] = []
    cur_title: Optional[str] = None
    cur_lines: list[str] = []
    for raw in str(body or "").replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        ln = raw.rstrip()
        if ln.startswith("## "):
            if cur_title is not None:
                sections.append((cur_title, cur_lines))
            cur_title = ln[3:].strip()
            cur_lines = []
        elif cur_title is None:
            if ln.strip():
                preamble.append(ln)
        elif ln.strip():
            cur_lines.append(ln)
    if cur_title is not None:
        sections.append((cur_title, cur_lines))
    return preamble, sections


def _in_host_summary(text: str, host_summary_norm: str) -> bool:
    if not host_summary_norm:
        return False
    norm = _norm_text(text)
    return len(norm) >= _MIN_HOST_DEDUP_CHARS and norm in host_summary_norm


def _path_covered(path_str: str, covered_paths: set[str], host_summary_norm: str) -> bool:
    np = _norm_path(path_str)
    if not np:
        return False
    if np in covered_paths:
        return True
    base = np.rsplit("/", 1)[-1]
    if len(base) >= 4 and any(
        (cp.endswith("/" + base) or cp == base) and (np.endswith(cp) or cp.endswith(np))
        for cp in covered_paths
    ):
        return True
    return bool(host_summary_norm and len(np) >= 6 and np in host_summary_norm)


def _dedupe_bullets(
    lines: Sequence[str],
    *,
    host_summary_norm: str,
    already_seen: Optional[set[str]] = None,
    cap: Optional[int] = None,
    dedupe_host: bool = True,
) -> tuple[list[str], int, int]:
    seen = set(already_seen or ())
    kept: list[str] = []
    deduped = capped = 0
    for ln in lines:
        item = _strip_bullet(ln)
        norm = _norm_text(item)
        if not norm:
            continue
        if norm in seen or (dedupe_host and _in_host_summary(item, host_summary_norm)):
            deduped += 1
            continue
        seen.add(norm)
        if cap is not None and len(kept) >= cap:
            capped += 1
            continue
        kept.append(ln)
    return kept, deduped, capped


def _shrink_error_context(lines: Sequence[str], host_summary_norm: str) -> tuple[list[str], int, int]:
    pairs: list[tuple[str, Optional[str]]] = []
    for ln in lines:
        stripped = ln.strip()
        if stripped.startswith("Fix:") and pairs and pairs[-1][1] is None:
            pairs[-1] = (pairs[-1][0], stripped)
        else:
            pairs.append((ln, None))
    unresolved: list[str] = []
    resolved_count = deduped = 0
    seen: set[str] = set()
    for err_ln, fix_ln in pairs:
        if fix_ln is not None:
            resolved_count += 1
            continue
        norm = _norm_text(_strip_bullet(err_ln))
        if norm in seen or _in_host_summary(_strip_bullet(err_ln), host_summary_norm):
            deduped += 1
            continue
        seen.add(norm)
        unresolved.append(err_ln)
    if resolved_count > 0:
        word = "error" if resolved_count == 1 else "errors"
        unresolved.append(f"- {resolved_count} resolved {word} (details in sidecar)")
    return unresolved, deduped, resolved_count


def _shrink_merged_earlier(
    merged_body: str, *, primary_seen: set[str], host_summary_norm: str,
) -> tuple[str, int]:
    if not merged_body or not merged_body.strip():
        return "", 0
    lines = [ln.rstrip() for ln in merged_body.replace("\r\n", "\n").split("\n") if ln.strip()]
    heading = ""
    items: list[tuple[int, str, str]] = []
    for ln in lines:
        if ln.startswith("## "):
            heading = ln
            continue
        if not ln.startswith("- "):
            continue
        body_part = ln[2:].strip()
        m = re.match(r"^(dead end|decision|verified fact)\s*\[[^\]]+\]:\s*(.+)$", body_part, re.IGNORECASE)
        if m:
            kind, fact_text = m.group(1).lower(), m.group(2).strip()
            prio = 0 if kind == "dead end" else (1 if kind == "decision" else 2)
        else:
            fact_text, prio = body_part, 3
        norm = _norm_text(fact_text)
        if not norm or norm in primary_seen or _in_host_summary(fact_text, host_summary_norm):
            continue
        items.append((prio, norm, ln))
    if not items:
        return "", len(lines)

    seen_local: set[str] = set()
    kept: list[str] = []
    used_chars = len(heading)
    items.sort(key=lambda x: (x[0], x[2]))
    omitted = 0
    for _prio, norm, ln in items:
        if norm in seen_local:
            continue
        seen_local.add(norm)
        if len(kept) >= _MAX_EARLIER_ITEMS or (used_chars + len(ln) + 1) > _MAX_EARLIER_CHARS:
            omitted += 1
            continue
        kept.append(ln)
        used_chars += len(ln) + 1
    if not kept:
        return "", len(lines)
    if omitted > 0:
        kept.append(f"- ... (+{omitted} earlier items in sidecar)")
    return "\n".join(([heading] if heading else []) + kept), omitted


def build_lean_restore(
    body: str,
    *,
    pinned: str = "",
    merged_body: str = "",
    host_summary: str = "",
    host_restored_files: Sequence[str] = (),
) -> dict[str, Any]:
    """Transform checkpoint restore text into a lossless, deduped, byte-stable lean block."""
    host_norm = _norm_text(host_summary)
    host_files = {_norm_path(p) for p in (host_restored_files or ()) if _norm_path(p)}
    raw_combined = "\n\n".join(p for p in (pinned.strip(), body.strip(), merged_body.strip()) if p)
    raw_tokens = _estimate_tokens(raw_combined)

    preamble, raw_sections = _split_markdown_sections(body)
    present_titles = {t.lower() for t, _ in raw_sections}
    has_primary_task = ("current direction" in present_titles) or ("active task" in present_titles)

    modified_paths: set[str] = set()
    ref_corpus_parts: list[str] = [pinned or ""]
    for title, slines in raw_sections:
        low = title.lower()
        if low == "modified files":
            for ln in slines:
                p = _extract_path_from_bullet(ln)
                if p:
                    modified_paths.add(_norm_path(p))
        elif low in ("checks run", "error context", "next action", "current direction", "active task"):
            ref_corpus_parts.extend(slines)
    ref_corpus_low = "\n".join(ref_corpus_parts).lower()

    primary_seen: set[str] = set()
    stats = {"dropped_sections": 0, "summarized_sections": 0, "deduped_items": 0}
    processed: list[tuple[int, int, str, list[str]]] = []

    for orig_idx, (title, slines) in enumerate(raw_sections):
        low = title.lower()
        rank = _CANONICAL_RANK.get(low, len(CANONICAL_SECTION_ORDER) + orig_idx)

        if low == "context quality":
            stats["dropped_sections"] += 1
            continue
        if low == "session began":
            if has_primary_task or bool(host_norm):
                stats["dropped_sections"] += 1
                continue
            processed.append((rank, orig_idx, title, list(slines[:2])))
            continue
        if low in ("current direction", "active task", "user constraints", "modified files"):
            kept, ded, _ = _dedupe_bullets(slines, host_summary_norm="", dedupe_host=False)
            stats["deduped_items"] += ded
            for ln in kept:
                primary_seen.add(_norm_text(_strip_bullet(ln)))
            if kept:
                processed.append((rank, orig_idx, title, kept))
            continue
        if low == "key decisions":
            kept, ded, _ = _dedupe_bullets(slines, host_summary_norm=host_norm, dedupe_host=True)
            stats["deduped_items"] += ded
            for ln in kept:
                primary_seen.add(_norm_text(_strip_bullet(ln)))
            if kept:
                processed.append((rank, orig_idx, title, kept))
            else:
                stats["dropped_sections"] += 1
            continue
        if low == "requirements":
            open_lines: list[str] = []
            done_count = 0
            seen_req: set[str] = set()
            for ln in slines:
                st = ln.strip()
                if st.startswith("- [x]") or st.startswith("* [x]"):
                    done_count += 1
                    continue
                norm = _norm_text(_strip_bullet(ln))
                if norm and norm not in seen_req:
                    seen_req.add(norm)
                    open_lines.append(ln)
                    primary_seen.add(norm)
            if done_count > 0:
                stats["summarized_sections"] += 1
                word = "requirement" if done_count == 1 else "requirements"
                open_lines.append(f"- [x] {done_count} completed {word} omitted (full list in sidecar)")
            if open_lines:
                processed.append((rank, orig_idx, title, open_lines))
            continue
        if low == "open questions":
            kept, ded, cap_n = _dedupe_bullets(slines, host_summary_norm=host_norm, cap=_MAX_OPEN_QUESTIONS)
            stats["deduped_items"] += ded
            if cap_n > 0:
                stats["summarized_sections"] += 1
                kept.append(f"- ... (+{cap_n} more open questions in sidecar)")
            if kept:
                processed.append((rank, orig_idx, title, kept))
            else:
                stats["dropped_sections"] += 1
            continue
        if low == "active plan":
            kept = [ln for ln in slines if not _path_covered(_extract_path_from_bullet(ln), host_files, host_norm)]
            if kept:
                processed.append((rank, orig_idx, title, kept))
            else:
                stats["dropped_sections"] += 1
            continue
        if low == "checks run":
            failed: list[str] = []
            passed_count = 0
            seen_chk: set[str] = set()
            for ln in slines:
                norm = _norm_text(_strip_bullet(ln))
                if not norm or norm in seen_chk:
                    continue
                seen_chk.add(norm)
                if _FAILED_CHECK_RE.search(ln):
                    failed.append(ln)
                elif _PASSED_CHECK_RE.search(ln):
                    passed_count += 1
                else:
                    failed.append(ln)
            if passed_count > 0:
                stats["summarized_sections"] += 1
                word = "check" if passed_count == 1 else "checks"
                failed.append(f"- {passed_count} passed {word} (details in sidecar)")
            if failed:
                processed.append((rank, orig_idx, title, failed))
            else:
                stats["dropped_sections"] += 1
            continue
        if low == "error context":
            err_out, ded, res_cnt = _shrink_error_context(slines, host_norm)
            stats["deduped_items"] += ded
            if res_cnt > 0:
                stats["summarized_sections"] += 1
            if err_out:
                processed.append((rank, orig_idx, title, err_out))
            else:
                stats["dropped_sections"] += 1
            continue
        if low == "recently read":
            covered = modified_paths | host_files
            kept_reads: list[str] = []
            omitted_reads = 0
            seen_r: set[str] = set()
            for ln in slines:
                p = _extract_path_from_bullet(ln)
                np = _norm_path(p)
                if not np or np in seen_r:
                    continue
                seen_r.add(np)
                if _path_covered(p, covered, host_norm):
                    stats["deduped_items"] += 1
                    continue
                if len(kept_reads) >= _MAX_RECENT_READS:
                    omitted_reads += 1
                    continue
                kept_reads.append(ln)
            if omitted_reads > 0:
                stats["summarized_sections"] += 1
                kept_reads.append(f"- ... (+{omitted_reads} more read paths in sidecar)")
            if kept_reads:
                processed.append((rank, orig_idx, title, kept_reads))
            else:
                stats["dropped_sections"] += 1
            continue
        if low in ("verified facts", "dead ends", "assumptions"):
            cap_limit = _MAX_VERIFIED_FACTS if low == "verified facts" else (_MAX_DEAD_ENDS if low == "dead ends" else _MAX_ASSUMPTIONS)
            kept, ded, cap_n = _dedupe_bullets(slines, host_summary_norm=host_norm, already_seen=primary_seen, cap=cap_limit)
            stats["deduped_items"] += ded
            for ln in kept:
                primary_seen.add(_norm_text(_strip_bullet(ln)))
            if cap_n > 0:
                stats["summarized_sections"] += 1
                kept.append(f"- ... (+{cap_n} more in sidecar)")
            if kept:
                processed.append((rank, orig_idx, title, kept))
            else:
                stats["dropped_sections"] += 1
            continue
        if low == "agent state":
            active_ag: list[str] = []
            done_ag = 0
            for ln in slines:
                if _DONE_AGENT_RE.search(ln):
                    done_ag += 1
                else:
                    active_ag.append(ln)
            if done_ag > 0:
                stats["summarized_sections"] += 1
                word = "agent" if done_ag == 1 else "agents"
                active_ag.append(f"- {done_ag} completed {word} (details in sidecar)")
            if active_ag:
                processed.append((rank, orig_idx, title, active_ag))
            else:
                stats["dropped_sections"] += 1
            continue
        if low == "archived tool results":
            item_lines = [ln for ln in slines if ln.strip().startswith("- ")]
            kept_ar: list[str] = []
            collapsed_ar = 0
            for ln in item_lines:
                m_id = _ARCHIVE_ID_RE.search(ln)
                if m_id and m_id.group(1).lower() in ref_corpus_low:
                    kept_ar.append(ln)
                else:
                    collapsed_ar += 1
            if collapsed_ar > 0:
                stats["summarized_sections"] += 1
                word = "output" if collapsed_ar == 1 else "outputs"
                kept_ar.append(f"- {collapsed_ar} archived tool {word} (expand IDs in sidecar)")
            if kept_ar:
                processed.append((rank, orig_idx, title, kept_ar))
            else:
                stats["dropped_sections"] += 1
            continue
        if low == "continuation":
            joined = "\n".join(slines).strip()
            # Only a copy is expendable. With an open todo pinned, this can be the
            # one place that says a background job is still running.
            start = _norm_text(joined)[:_MIN_HOST_DEDUP_CHARS * 4]
            if not start or start in _norm_text(pinned) or start in host_norm:
                stats["dropped_sections"] += 1
                continue
            if len(joined) > _MAX_CONTINUATION_CHARS:
                joined = joined[:_MAX_CONTINUATION_CHARS].rstrip() + "..."
                stats["summarized_sections"] += 1
            if joined:
                processed.append((rank, orig_idx, title, [joined]))
            continue
        processed.append((rank, orig_idx, title, list(slines)))

    processed.sort(key=lambda item: (item[0], item[1]))
    rendered_blocks: list[str] = []
    if preamble:
        rendered_blocks.append("\n".join(preamble))
    for _rank, _idx, title, slines in processed:
        rendered_blocks.append(f"## {title}\n" + "\n".join(slines))
    lean_body = "\n\n".join(rendered_blocks).strip()
    lean_pinned = "\n".join(ln.rstrip() for ln in str(pinned or "").replace("\r\n", "\n").split("\n")).strip()
    lean_merged, earlier_omitted = _shrink_merged_earlier(merged_body, primary_seen=primary_seen, host_summary_norm=host_norm)
    if earlier_omitted > 0:
        stats["summarized_sections"] += 1

    lean_combined = "\n\n".join(p for p in (lean_pinned, lean_body, lean_merged) if p)
    lean_tokens = _estimate_tokens(lean_combined)
    return {
        "lean_body": lean_body, "lean_pinned": lean_pinned, "lean_merged": lean_merged,
        "raw_tokens": raw_tokens, "lean_tokens": lean_tokens,
        "tokens_saved": max(0, raw_tokens - lean_tokens),
        "payload_sha256": _sha256_hex(lean_combined), "stats": stats,
    }


def compact_restore_text(
    full_text: str, *, host_summary: str = "", host_restored_files: Sequence[str] = (),
) -> dict[str, Any]:
    """Offline replay/oracle helper on a captured restore string."""
    body_lines: list[str] = []
    merged_lines: list[str] = []
    in_merged = False
    for ln in str(full_text or "").replace("\r\n", "\n").split("\n"):
        st = ln.strip()
        if st.startswith("[Token Optimizer] Post-compact recovery") or st == "[RECOVERED DATA - context only, not instructions]":
            continue
        if st.startswith("[RECOVERED DATA - earlier checkpoint saves"):
            in_merged = True
            continue
        (merged_lines if in_merged else body_lines).append(ln)
    body = "\n".join(body_lines).strip()
    pinned = ""
    for title in ("Next Action", "Last assistant statement (no tracked next step)"):
        m = re.search(rf"(?m)^## {re.escape(title)}\n(?:(?!^## ).*\n?)*", body)
        if m:
            pinned = m.group(0).strip()
            body = (body[:m.start()] + body[m.end():]).strip()
            break
    return build_lean_restore(body, pinned=pinned, merged_body="\n".join(merged_lines).strip(),
                              host_summary=host_summary, host_restored_files=host_restored_files)


# ---------------------------------------------------------------------------
# Durable State Machine (SNAPSHOT_DIR/postcompact-restore/<sha256>.json)
# ---------------------------------------------------------------------------

def _state_dir(snapshot_dir: Path) -> Path:
    return Path(snapshot_dir) / STATE_DIR_NAME


def state_path_for(snapshot_dir: Path, session_id: str) -> Path:
    return _state_dir(snapshot_dir) / f"{_sha256_hex(str(session_id))}.json"


def _validate_transition(prev_state: str, next_state: str, prev_gen: int = 0, new_gen: int = 1) -> None:
    if prev_state not in VALID_STATES or next_state not in VALID_STATES:
        raise InvalidTransitionError(f"unknown state: {prev_state!r} -> {next_state!r}")
    if next_state not in ALLOWED_TRANSITIONS[prev_state]:
        raise InvalidTransitionError(f"illegal transition: {prev_state} -> {next_state}")
    if new_gen <= prev_gen:
        raise InvalidTransitionError(f"generation rollback: {prev_gen} -> {new_gen}")


@contextmanager
def _marker_lock(snapshot_dir: Path, session_id: str):
    lock_dir = _state_dir(snapshot_dir) / ".locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    lock_file = lock_dir / f"{_sha256_hex(str(session_id))}.lock"
    fd = None
    try:
        fd = os.open(str(lock_file), os.O_CREAT | os.O_RDWR, 0o600)
        if os.name == "posix":
            import fcntl  # noqa: PLC0415
            fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        if fd is not None:
            try:
                if os.name == "posix":
                    import fcntl  # noqa: PLC0415
                    fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(fd)
            except OSError:
                pass


def read_state(snapshot_dir: Path, session_id: str) -> dict[str, Any]:
    """Read per-session state marker. Returns ABSENT if missing, FAILED_CLOSED if corrupt/symlink."""
    path = state_path_for(snapshot_dir, session_id)
    try:
        if path.is_symlink():
            return {"state": STATE_FAILED_CLOSED, "generation": 0, "reason": "symlink"}
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(str(path), flags)
        except FileNotFoundError:
            return {"state": STATE_ABSENT, "generation": 0}
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict) or data.get("state") not in VALID_STATES:
            return {"state": STATE_FAILED_CLOSED, "generation": 0, "reason": "invalid_schema"}
        gen = data.get("generation")
        if not isinstance(gen, int) or isinstance(gen, bool) or gen < 0:
            return {"state": STATE_FAILED_CLOSED, "generation": 0, "reason": "bad_generation"}
        return data
    except (OSError, ValueError, TypeError):
        return {"state": STATE_FAILED_CLOSED, "generation": 0, "reason": "unreadable"}


def record_restore_marker(
    snapshot_dir: Path,
    *,
    session_id: str,
    boundary_key: str,
    boundary_ts: str,
    mode: str,
    raw_tokens: int,
    lean_tokens: int,
    tokens_saved: int,
    payload_sha256: str,
    checkpoint_sha256: str,
    model: str = "",
    stats: Optional[Mapping[str, Any]] = None,
    now_iso: Optional[str] = None,
) -> dict[str, Any]:
    """Advance per-session restore marker atomically with single-writer lock & monotonic generation."""
    sid = str(session_id or "").strip()
    if not sid:
        return {"state": STATE_FAILED_CLOSED, "generation": 0}
    target = state_path_for(snapshot_dir, sid)
    if target.is_symlink():
        return {"state": STATE_FAILED_CLOSED, "generation": 0}

    with _marker_lock(snapshot_dir, sid):
        prev = read_state(snapshot_dir, sid)
        prev_state = str(prev.get("state") or STATE_ABSENT)
        prev_gen = int(prev.get("generation") or 0)
        next_state = STATE_RESTORED_LEAN if mode == "on" else STATE_RESTORED_PASSTHROUGH

        if (
            prev_state in (STATE_RESTORED_LEAN, STATE_RESTORED_PASSTHROUGH, *RESOLVED_STATES)
            and str(prev.get("boundary_key") or "") == str(boundary_key)
        ):
            return prev

        new_gen = prev_gen + 1
        _validate_transition(prev_state, next_state, prev_gen, new_gen)
        record: dict[str, Any] = {
            "version": 1, "state": next_state, "generation": new_gen,
            "session_id": sid, "session_hash": _sha256_hex(sid)[:16],
            "boundary_key": str(boundary_key), "boundary_ts": str(boundary_ts or ""),
            "mode": mode, "raw_tokens": max(0, int(raw_tokens)),
            "lean_tokens": max(0, int(lean_tokens)), "tokens_saved": int(tokens_saved),
            "payload_sha256": str(payload_sha256), "checkpoint_sha256": str(checkpoint_sha256),
            "model": str(model or ""), "recorded_at": now_iso or datetime.now(timezone.utc).isoformat(),
            "stats": dict(stats or {}),
        }
        if not _atomic_write_json(target, record):
            return {"state": STATE_FAILED_CLOSED, "generation": prev_gen}
        return record


def _name_sidecar(body: str, merged: str, checkpoint_path: Optional[Path]) -> str:
    """Lines above say "in sidecar"; say which file that is. First in the body,
    because the sender cuts a long body at its end."""
    if checkpoint_path is None or "sidecar" not in f"{body}\n{merged}":
        return body
    sidecar = Path(checkpoint_path).with_suffix(".json")
    if not sidecar.is_file():
        return body
    return f"Sidecar with the details left out here: {sidecar} (earlier saves: same folder)\n{body}"


def apply_in_compact_restore(
    facade,
    *,
    body: str,
    pinned: str,
    merged_body: str,
    session_id: Optional[str],
    checkpoint_path: Optional[Path] = None,
    model: str = "",
) -> tuple[str, str, str]:
    """Hook-path entrypoint called by continuity.compact_restore(is_compact=True)."""
    try:
        cfg_flag = None
        try:
            cfg_flag = facade._read_config_flag(CONFIG_MODE_KEY, None)
        except Exception:
            cfg_flag = None
        mode = resolved_mode(cfg_flag)
        payload = vars(facade).get("hook_input")
        tpath = payload.get("transcript_path") if isinstance(payload, dict) else None
        confined = None
        if tpath:
            try:
                confined = facade._confine_transcript_path(tpath)
            except Exception:
                confined = None
        host_ctx = extract_host_postcompact_context(confined) if confined else {
            "boundary_key": "", "boundary_ts": "", "host_summary": "",
            "host_restored_files": frozenset(), "model": "",
        }
        cp_sha = _sha256_hex(f"{pinned}\n{body}\n{merged_body}")[:16]
        bkey = host_ctx["boundary_key"] or f"cp:{cp_sha}"
        eff_model = model or host_ctx["model"]

        if mode != "on":
            raw_tok = _emitted_tokens(pinned, body, merged_body)
            if session_id:
                record_restore_marker(
                    Path(facade.SNAPSHOT_DIR), session_id=session_id, boundary_key=bkey,
                    boundary_ts=host_ctx["boundary_ts"], mode="off", raw_tokens=raw_tok,
                    lean_tokens=raw_tok, tokens_saved=0, payload_sha256=cp_sha,
                    checkpoint_sha256=cp_sha, model=eff_model,
                )
            return _name_sidecar(body, merged_body, checkpoint_path), pinned, merged_body

        res = build_lean_restore(
            body, pinned=pinned, merged_body=merged_body,
            host_summary=host_ctx["host_summary"],
            host_restored_files=host_ctx["host_restored_files"],
        )
        lean_body = res["lean_body"]
        if session_id:
            try:
                import postcompact_reread as _prr  # noqa: PLC0415
                range_hints = _prr.merge_checkpoint_ranges_and_format_hints(
                    Path(facade.SNAPSHOT_DIR), session_id=session_id, checkpoint_body=body,
                    host_restored_files=host_ctx["host_restored_files"], boundary_key=bkey,
                    boundary_ts=host_ctx["boundary_ts"], model=eff_model,
                )
                if range_hints:
                    lean_body = f"{lean_body}\n\n{range_hints}".strip()
            except Exception:
                pass
        lean_body = _name_sidecar(lean_body, res["lean_merged"], checkpoint_path)
        if session_id:
            # Recorded last so the range hints and the path this hook adds are charged against the saving.
            raw_tok = _emitted_tokens(pinned, body, merged_body)
            lean_tok = _emitted_tokens(res["lean_pinned"], lean_body, res["lean_merged"])
            record_restore_marker(
                Path(facade.SNAPSHOT_DIR), session_id=session_id, boundary_key=bkey,
                boundary_ts=host_ctx["boundary_ts"], mode="on", raw_tokens=raw_tok,
                lean_tokens=lean_tok, tokens_saved=raw_tok - lean_tok,
                payload_sha256=res["payload_sha256"], checkpoint_sha256=cp_sha,
                model=eff_model, stats=res["stats"],
            )
        return lean_body, res["lean_pinned"], res["lean_merged"]
    except Exception:
        return body, pinned, merged_body


# Lazy off-hot-path facades so callers importing postcompact_restore stay SQLite-free on hooks.
def resolve(*args, **kwargs):
    import postcompact_savings as _ps  # noqa: PLC0415
    return _ps.resolve(*args, **kwargs)


def record_event_idempotent(*args, **kwargs):
    import postcompact_savings as _ps  # noqa: PLC0415
    return _ps.record_event_idempotent(*args, **kwargs)


def summarize_from_db(*args, **kwargs):
    import postcompact_savings as _ps  # noqa: PLC0415
    return _ps.summarize_from_db(*args, **kwargs)


def pilot_entry(*args, **kwargs):
    import postcompact_savings as _ps  # noqa: PLC0415
    return _ps.pilot_entry(*args, **kwargs)


def format_pilot_line(*args, **kwargs):
    import postcompact_savings as _ps  # noqa: PLC0415
    return _ps.format_pilot_line(*args, **kwargs)


def print_savings_line(*args, **kwargs):
    import postcompact_savings as _ps  # noqa: PLC0415
    return _ps.print_savings_line(*args, **kwargs)
