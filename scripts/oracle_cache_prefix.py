#!/usr/bin/env python3
"""Cross-session first-request prefix-identity & cache-break cause analyzer.

Used by scripts/oracle_cache_ttl.py. Strictly in-memory, aggregates-only,
closed-set allowlisted strings, Python 3.9+ stdlib only (`python3 -I -S -B`).
Never emits raw transcript text, paths, hashes, dates, branch names, or tool names.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
import hashlib
import json
from pathlib import Path
import re
import statistics
import sys
from typing import Any, Optional, Sequence

_SCRIPTS_DIR = Path(__file__).resolve().parent
try:
    from scripts import bench_replay as _replay
    from scripts import oracle_cache_mcp as _mcp
except ImportError:
    if str(_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(_SCRIPTS_DIR))
    import bench_replay as _replay
    import oracle_cache_mcp as _mcp

TTL_1H_SECONDS = 3600.0
MULT_READ, MULT_WRITE_5M, MULT_WRITE_1H = 0.1, 1.25, 2.0

DIVERGENCE_CAUSES: tuple[str, ...] = (
    "date_or_timestamp",
    "cwd_or_workspace",
    "git_status_or_branch",
    "env_or_runtime_meta",
    "session_start_hook_to",
    "session_start_hook_other",
    "skill_list_order_only",
    "skill_list_content",
    "mcp_list_order_only",
    "mcp_list_content",
    "instructions_or_memory",
    "identical_captured_prefix",
    "no_prefix_text_in_transcript",
    "other_divergence",
)

FINE_BREAK_SUBCAUSES: tuple[str, ...] = (
    "to_managed_block_or_hook_change",
    "mcp_or_tool_schema_change",
    "skill_or_agent_listing_change",
    "instructions_or_claude_md_change",
    "system_or_env_change",
    "same_model_prefix_meta_change",
    "same_model_unexplained_break",
    "model_switch_break",
)

ALLOWED_PREFIX_REPORT_STRINGS: frozenset[str] = frozenset({
    "first_request_prefix_identity",
    "first_request_summary",
    "total_claude_first_requests",
    "first_requests_with_write",
    "first_request_write_tokens",
    "first_request_write_units",
    "first_request_write_pct_of_bill",
    "first_request_write_tokens_median",
    "first_request_write_tokens_mean",
    "warm_predecessor_pairs_within_1h",
    "warm_predecessor_same_cwd_within_1h",
    "warm_predecessor_cross_cwd_within_1h",
    "warm_predecessor_write_tokens",
    "warm_predecessor_write_units",
    "warm_predecessor_write_pct_of_bill",
    "warm_predecessor_zero_cache_read",
    "warm_predecessor_partial_cache_read",
    "warm_predecessor_cache_read_tokens",
    "warm_predecessor_cache_read_share_pct",
    "prefix_identity_lifetimes",
    "sessions_with_captured_prefix_text",
    "distinct_full_prefix_hashes",
    "identical_prefix_clusters_ge_2",
    "identical_prefix_lifetime_median_min",
    "identical_prefix_lifetime_max_min",
    "identical_prefix_consecutive_run_median",
    "lcp_before_divergence_median_tokens",
    "lcp_before_divergence_mean_tokens",
    "distinct_pre_divergence_hashes",
    "early_divergence_causes",
    "pairs",
    "pct_of_warm_pairs",
    "write_tokens",
    "write_units",
    "pct_of_bill",
    "to_owned_injection_ceiling",
    "sessions_with_to_prefix_content",
    "to_prefix_tokens_median",
    "to_prefix_tokens_total",
    "pairs_with_to_divergence",
    "pairs_where_to_is_first_divergence",
    "strict_to_ceiling_tokens",
    "strict_to_ceiling_units",
    "strict_to_ceiling_pct_of_bill",
    "upper_bound_to_involved_tokens",
    "upper_bound_to_involved_units",
    "upper_bound_to_involved_pct_of_bill",
    "fine_break_subcauses",
}) | set(DIVERGENCE_CAUSES) | set(FINE_BREAK_SUBCAUSES) | _mcp.ALLOWED_MCP_REPORT_STRINGS

_TO_MARKER_RE = re.compile(
    r"(\[Token Optimizer\b|<!--\s*/?TOKEN_OPTIMIZER:|<!--/?TO:R-->|"
    r"\bcodemap\.py\s+outline\b|##\s+Model\s*&\s*Effort\s+Routing\b|"
    r"##\s+Session\s+Coaching\s*\(by\s+Token\s+Optimizer\))",
    re.IGNORECASE,
)
_DATE_TS_RE = re.compile(
    r"(?:\b\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2})?)?\b|"
    r"\b(?:Today'?s|Current)\s+date\b|"
    r"\b(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun),?\s+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+\d{1,2}\b)",
    re.IGNORECASE,
)
_GIT_RE = re.compile(
    r"(?:gitStatus:|Current\s+branch:|Status:|Recent\s+commits:|"
    r"\bgit\s+status\b|\bbranch:\s*\S+)",
    re.IGNORECASE,
)
_CWD_RE = re.compile(
    r"(?:Primary\s+working\s+directory:|Working\s+directory:|\bcwd\s*[:=]|"
    r"/(?:Users|home|workspace|var|tmp)/[^\s\"']+)",
    re.IGNORECASE,
)
_ENV_RE = re.compile(
    r"(?:<env>|<environment_context>|x-anthropic-billing-header:|"
    r"\bPlatform:|\bOS\s+Version:|\bShell:|\bsession[_-]?id\b|\bclaude[_-]?code\b)",
    re.IGNORECASE,
)
_SYS_REMINDER_RE = re.compile(r"<system-reminder>([\s\S]*?)</system-reminder>", re.IGNORECASE)


def _sha16(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:16]


def _render_stable(obj: Any) -> str:
    if isinstance(obj, str):
        return obj
    try:
        return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError):
        return _replay.render(obj)


def _norm_lines(text: str) -> list[str]:
    return [ln.strip() for ln in text.splitlines() if ln.strip()]


def _is_order_only_diff(a: str, b: str) -> bool:
    if a == b:
        return False
    la, lb = _norm_lines(a), _norm_lines(b)
    return bool(la) and len(la) == len(lb) and sorted(la) == sorted(lb)


def _extract_to_segments(text: str) -> list[str]:
    """Extract Token Optimizer-owned chunks from a block without retaining user prose."""
    out: list[str] = []
    for line in text.splitlines():
        if _TO_MARKER_RE.search(line):
            out.append(line.strip())
    return out


@dataclass
class FirstRequestPrefixProfile:
    """In-memory prefix snapshot captured up to a session's first Claude API request."""
    session_idx: int
    model_hash: str
    is_subagent: bool
    cwd_hash: str
    git_branch_hash: str
    cli_version_hash: str
    first_ts: Optional[float]
    last_ts: Optional[float]
    first_cache_read: int
    first_cache_write_1h: int
    first_cache_write_5m: int
    # Ordered prefix slots in Anthropic prompt-cache order
    slots: dict[str, str] = field(default_factory=dict)
    to_owned_text: str = ""
    mcp_snapshot: _mcp.McpPrefixSnapshot = field(default_factory=_mcp.McpPrefixSnapshot)
    req_meta: _mcp.RequestMetaSnapshot = field(default_factory=_mcp.RequestMetaSnapshot)

    @property
    def first_cache_write_total(self) -> int:
        return self.first_cache_write_1h + self.first_cache_write_5m

    @property
    def first_write_units(self) -> float:
        return self.first_cache_write_1h * MULT_WRITE_1H + self.first_cache_write_5m * MULT_WRITE_5M

    @property
    def first_write_mult(self) -> float:
        tot = self.first_cache_write_total
        return (self.first_write_units / float(tot)) if tot > 0 else MULT_WRITE_1H

    @property
    def ordered_segments(self) -> list[tuple[str, str]]:
        order = (
            "tools", "mcp_instructions", "system", "instructions",
            "skill_listing", "agent_listing",
            "session_start_hook_to", "session_start_hook_other",
            "first_user_reminders",
        )
        return [(k, self.slots[k]) for k in order if self.slots.get(k)]

    @property
    def full_text(self) -> str:
        return "\n\n".join(txt for _, txt in self.ordered_segments)

    @property
    def has_captured_text(self) -> bool:
        return bool(self.ordered_segments)


class PrefixBreakTracker:
    """Per-session helper attached to CacheTtlObserver for prefix & mid-session break tracking."""

    def __init__(self) -> None:
        self._seen_first_req = False
        self._slots: dict[str, list[str]] = {}
        self._to_chunks: list[str] = []
        self._git_branch_hash = ""
        self._cli_version_hash = ""
        self._cwd_hash = ""
        # Changes observed since the previous request (for fine within-TTL break attribution)
        self._pending_changes: set[str] = set()
        self._prev_cwd_hash = ""
        self._prev_branch_hash = ""
        self._slot_digests: dict[str, str] = {}
        self.req_change_flags: dict[int, frozenset[str]] = {}
        self.mcp_tracker = _mcp.McpPrefixTracker()

    def _record_slot(self, slot: str, text: str) -> None:
        clean = text.strip()
        if not clean:
            return
        digest = _sha16(clean)
        prev_d = self._slot_digests.get(slot)
        if prev_d == digest:
            return
        self._slot_digests[slot] = digest
        if self._seen_first_req:
            self._pending_changes.add(slot)
            if _TO_MARKER_RE.search(clean):
                self._pending_changes.add("to_content")
            return
        self._slots.setdefault(slot, []).append(clean)
        if slot == "session_start_hook_to":
            self._to_chunks.append(clean)
        else:
            to_lines = _extract_to_segments(clean)
            if to_lines:
                self._to_chunks.extend(to_lines)

    def on_row(self, row: dict[str, Any], session_cwd: str) -> None:
        self.mcp_tracker.on_row(row)
        if session_cwd:
            ch = _sha16("cwd:" + session_cwd)
            if self._prev_cwd_hash and ch != self._prev_cwd_hash and self._seen_first_req:
                self._pending_changes.add("cwd")
            self._prev_cwd_hash = ch
            self._cwd_hash = ch
        branch = row.get("gitBranch")
        if isinstance(branch, str) and branch.strip():
            bh = _sha16("branch:" + branch.strip())
            if self._prev_branch_hash and bh != self._prev_branch_hash and self._seen_first_req:
                self._pending_changes.add("git_branch")
            self._prev_branch_hash = bh
            self._git_branch_hash = bh
        ver = row.get("version")
        if isinstance(ver, str) and ver.strip() and not self._cli_version_hash:
            self._cli_version_hash = _sha16("ver:" + ver.strip())

        rtype = row.get("type")
        attachment = row.get("attachment") if isinstance(row.get("attachment"), dict) else None
        if rtype == "attachment" and attachment:
            atype = attachment.get("type")
            if atype == "skill_listing" and attachment.get("content"):
                self._record_slot("skill_listing", _render_stable(attachment["content"]))
            elif atype == "deferred_tools_delta":
                txt = _render_stable({
                    "addedLines": attachment.get("addedLines") or [],
                    "removedNames": attachment.get("removedNames") or [],
                    "surfacedDefinitions": attachment.get("surfacedDefinitions") or [],
                })
                self._record_slot("tools", txt)
            elif atype == "mcp_instructions_delta":
                txt = _render_stable({
                    "addedNames": attachment.get("addedNames") or [],
                    "addedBlocks": attachment.get("addedBlocks") or [],
                    "removedNames": attachment.get("removedNames") or [],
                })
                self._record_slot("mcp_instructions", txt)
            elif atype == "agent_listing_delta":
                txt = _render_stable({
                    "addedLines": attachment.get("addedLines") or [],
                    "removedNames": attachment.get("removedNames") or [],
                })
                self._record_slot("agent_listing", txt)
            elif atype == "instructions":
                parts = [_render_stable(item.get("content")) for item in (attachment.get("files") or ())
                         if isinstance(item, dict) and item.get("content")]
                if parts:
                    self._record_slot("instructions", "\n".join(parts))
            elif atype == "hook_additional_context" and attachment.get("content"):
                txt = _render_stable(attachment["content"])
                if attachment.get("hookEvent") == "SessionStart":
                    slot = "session_start_hook_to" if _TO_MARKER_RE.search(txt) else "session_start_hook_other"
                    self._record_slot(slot, txt)
                elif self._seen_first_req and _TO_MARKER_RE.search(txt):
                    self._pending_changes.add("to_content")

        if rtype == "system" and row.get("subtype") == "init":
            for fld in ("system", "system_prompt"):
                if row.get(fld):
                    self._record_slot("system", _render_stable(row[fld]))
            if row.get("tools"):
                self._record_slot("tools", _render_stable(row["tools"]))
        if rtype != "system" and row.get("system"):
            self._record_slot("system", _render_stable(row["system"]))
        if row.get("tools") and not (rtype == "system" and row.get("subtype") == "init"):
            self._record_slot("tools", _render_stable(row["tools"]))

        if not self._seen_first_req and rtype == "user" and isinstance(row.get("message"), dict):
            ucontent = row["message"].get("content")
            utext = ucontent if isinstance(ucontent, str) else _replay.render(ucontent)
            for match in _SYS_REMINDER_RE.finditer(utext):
                body = match.group(1).strip()
                if not body:
                    continue
                if _TO_MARKER_RE.search(body):
                    self._record_slot("session_start_hook_to", body)
                else:
                    self._record_slot("first_user_reminders", body)

    def on_request(self, req_index: int) -> None:
        if not self._seen_first_req:
            self._seen_first_req = True
            self.mcp_tracker.on_first_request()
            self.req_change_flags[req_index] = frozenset()
            self._pending_changes.clear()
            return
        if req_index not in self.req_change_flags:
            self.req_change_flags[req_index] = frozenset(self._pending_changes)
            self._pending_changes.clear()

    def build_profile(
        self,
        session_idx: int,
        first_req: Any,
        last_ts: Optional[float],
        *,
        last_ttl_s: float = 0.0,
    ) -> FirstRequestPrefixProfile:
        joined_slots = {k: "\n".join(v) for k, v in self._slots.items() if v}
        first_ttl_s = (
            TTL_1H_SECONDS if first_req.cache_write_1h > first_req.cache_write_5m
            else (300.0 if first_req.cache_write_5m > 0 else 0.0)
        )
        eff_last_ttl = last_ttl_s if last_ttl_s > 0.0 else first_ttl_s
        return FirstRequestPrefixProfile(
            session_idx=session_idx,
            model_hash=first_req.model_hash,
            is_subagent=first_req.is_subagent,
            cwd_hash=self._cwd_hash,
            git_branch_hash=self._git_branch_hash,
            cli_version_hash=self._cli_version_hash,
            first_ts=first_req.timestamp_s,
            last_ts=last_ts,
            first_cache_read=first_req.cache_read,
            first_cache_write_1h=first_req.cache_write_1h,
            first_cache_write_5m=first_req.cache_write_5m,
            slots=joined_slots,
            to_owned_text="\n".join(self._to_chunks),
            mcp_snapshot=self.mcp_tracker.build_mcp_snapshot(),
            req_meta=self.mcp_tracker.build_req_meta(
                raw_model_hash=first_req.model_hash,
                first_ttl_s=first_ttl_s,
                last_ttl_s=eff_last_ttl,
            ),
        )


def classify_break_subcause(
    req: Any,
    prev_req: Any,
    change_flags: frozenset[str],
) -> str:
    """Classify a within-TTL cache break into a closed-set privacy-safe subcause."""
    if req.model_hash != prev_req.model_hash:
        return "model_switch_break"
    if "to_content" in change_flags or "session_start_hook_to" in change_flags:
        return "to_managed_block_or_hook_change"
    if "tools" in change_flags or "mcp_instructions" in change_flags:
        return "mcp_or_tool_schema_change"
    if "skill_listing" in change_flags or "agent_listing" in change_flags:
        return "skill_or_agent_listing_change"
    if "instructions" in change_flags:
        return "instructions_or_claude_md_change"
    if "system" in change_flags or "cwd" in change_flags or "git_branch" in change_flags:
        return "system_or_env_change"
    if req.prefix_tokens != prev_req.prefix_tokens:
        return "same_model_prefix_meta_change"
    return "same_model_unexplained_break"


def _lcp_bytes(a: str, b: str) -> int:
    limit = min(len(a), len(b))
    i = 0
    while i < limit and a[i] == b[i]:
        i += 1
    return i


def _classify_text_window(slot: str, window_a: str, window_b: str, full_a: str, full_b: str) -> str:
    if slot == "session_start_hook_to":
        return "session_start_hook_to"
    if slot == "session_start_hook_other":
        return "session_start_hook_other"
    if slot == "skill_listing":
        return "skill_list_order_only" if _is_order_only_diff(full_a, full_b) else "skill_list_content"
    if slot in ("tools", "mcp_instructions"):
        return "mcp_list_order_only" if _is_order_only_diff(full_a, full_b) else "mcp_list_content"
    combined = window_a + "\n" + window_b
    if _TO_MARKER_RE.search(combined):
        return "session_start_hook_to"
    if _DATE_TS_RE.search(combined):
        return "date_or_timestamp"
    if _GIT_RE.search(combined):
        return "git_status_or_branch"
    if _CWD_RE.search(combined):
        return "cwd_or_workspace"
    if _ENV_RE.search(combined):
        return "env_or_runtime_meta"
    if slot == "instructions":
        return "instructions_or_memory"
    return "other_divergence"


def _compare_pair(
    cur: FirstRequestPrefixProfile,
    prev: FirstRequestPrefixProfile,
) -> tuple[str, int, str, bool, bool, int, Optional[str], bool]:
    """Compare cur vs warm predecessor prev.

    Returns:
      (first_divergence_cause, lcp_tokens, pre_div_hash, to_differed, to_is_first,
       downstream_after_to_tokens, mcp_class, mcp_late_involved)
    """
    to_differed = (cur.to_owned_text != prev.to_owned_text) and bool(cur.to_owned_text or prev.to_owned_text)
    if not cur.has_captured_text or not prev.has_captured_text:
        # No verbatim prefix text in transcript: classify from row-level metadata honestly.
        if cur.cwd_hash and prev.cwd_hash and cur.cwd_hash != prev.cwd_hash:
            return "cwd_or_workspace", 0, _sha16("empty"), to_differed, False, 0, None, False
        if cur.git_branch_hash and prev.git_branch_hash and cur.git_branch_hash != prev.git_branch_hash:
            return "git_status_or_branch", 0, _sha16("empty"), to_differed, False, 0, None, False
        if cur.cli_version_hash and prev.cli_version_hash and cur.cli_version_hash != prev.cli_version_hash:
            return "env_or_runtime_meta", 0, _sha16("empty"), to_differed, False, 0, None, False
        return "no_prefix_text_in_transcript", 0, _sha16("empty"), to_differed, False, 0, None, False

    cur_segs = cur.ordered_segments
    prev_segs = prev.ordered_segments
    common_prefix_parts: list[str] = []
    first_cause = "identical_captured_prefix"
    to_is_first = False
    downstream_after_to = 0
    mcp_class: Optional[str] = None
    mcp_late = False

    max_len = max(len(cur_segs), len(prev_segs))
    for idx in range(max_len):
        k_a, txt_a = cur_segs[idx] if idx < len(cur_segs) else ("", "")
        k_b, txt_b = prev_segs[idx] if idx < len(prev_segs) else ("", "")
        if k_a == k_b and txt_a == txt_b:
            common_prefix_parts.append(txt_a)
            continue
        if k_a == k_b:
            pos = _lcp_bytes(txt_a, txt_b)
            if pos > 0:
                common_prefix_parts.append(txt_a[:pos])
            win_a = txt_a[max(0, pos - 80):pos + 240]
            win_b = txt_b[max(0, pos - 80):pos + 240]
            first_cause = _classify_text_window(k_a, win_a, win_b, txt_a, txt_b)
        else:
            slot = k_a or k_b
            first_cause = _classify_text_window(slot, txt_a[:240], txt_b[:240], txt_a, txt_b)
        if first_cause in ("mcp_list_order_only", "mcp_list_content"):
            mcp_class, mcp_late = _mcp.classify_mcp_divergence(cur.mcp_snapshot, prev.mcp_snapshot)
            first_cause = "mcp_list_order_only" if mcp_class == "mcp_same_servers_reordered" else "mcp_list_content"
        elif first_cause == "session_start_hook_to":
            to_is_first = True
            rest = "\n".join(t for _, t in cur_segs[idx:])
            downstream_after_to = _replay.estimate(rest)
        break

    common_text = "\n\n".join(common_prefix_parts)
    lcp_tok = _replay.estimate(common_text) if common_text else 0
    return first_cause, lcp_tok, _sha16(common_text), to_differed, to_is_first, downstream_after_to, mcp_class, mcp_late


def analyze_first_request_prefix_identity(
    profiles: Sequence[FirstRequestPrefixProfile],
    ref_total: float,
) -> dict[str, Any]:
    """Produce strictly allowlisted aggregate cross-session prefix-identity metrics."""
    ordered = sorted(
        profiles,
        key=lambda p: (
            0 if p.first_ts is not None else 1,
            p.first_ts if p.first_ts is not None else 0.0,
            p.session_idx,
        ),
    )
    total_first = len(ordered)
    with_write = [p for p in ordered if p.first_cache_write_total > 0]
    first_write_tok = sum(p.first_cache_write_total for p in with_write)
    first_write_u = sum(p.first_write_units for p in with_write)
    write_tok_list = [p.first_cache_write_total for p in with_write]

    # Lifetime clustering for identical captured full prefixes (hashes stay strictly internal).
    captured = [p for p in ordered if p.has_captured_text]
    cluster_times: dict[str, list[float]] = {}
    consecutive_runs: list[int] = []
    prev_full_hash: Optional[str] = None
    cur_run = 0
    for p in captured:
        fh = _sha16(p.full_text)
        if p.first_ts is not None:
            cluster_times.setdefault(fh, []).append(p.first_ts)
        else:
            cluster_times.setdefault(fh, [])
        if fh == prev_full_hash:
            cur_run += 1
        else:
            if cur_run > 0:
                consecutive_runs.append(cur_run)
            prev_full_hash = fh
            cur_run = 1
    if cur_run > 0:
        consecutive_runs.append(cur_run)

    lifetimes_min = [
        (max(ts_list) - min(ts_list)) / 60.0
        for ts_list in cluster_times.values()
        if len(ts_list) >= 2
    ]

    # Warm-predecessor pairing within 1h TTL (same model + same main/subagent role).
    # Track most recent active session per (model_hash, is_subagent).
    last_by_key: dict[tuple[str, bool], FirstRequestPrefixProfile] = {}
    warm_pairs = warm_same_cwd = warm_cross_cwd = 0
    warm_write_tok = warm_cr_tok = warm_zero_cr = warm_partial_cr = 0
    warm_write_u = 0.0
    lcp_tokens_list: list[int] = []
    pre_div_hashes: set[str] = set()

    cause_stats: dict[str, dict[str, Any]] = {
        c: {"pairs": 0, "write_tokens": 0, "write_units": 0.0} for c in DIVERGENCE_CAUSES
    }
    mcp_stats: dict[str, dict[str, Any]] = {
        mc: {"pairs": 0, "write_tokens": 0, "write_units": 0.0} for mc in _mcp.MCP_DIVERGENCE_CLASSES
    }
    mcp_stats["mcp_different_server_set"].update({
        "same_cwd_pairs": 0, "cross_cwd_pairs": 0, "late_connect_involved_pairs": 0,
    })
    ident_stats: dict[str, dict[str, Any]] = {
        sc: {"pairs": 0, "write_tokens": 0, "write_units": 0.0} for sc in _mcp.IDENTICAL_REWRITE_SUBCAUSES
    }
    cold_records: list[tuple[Optional[float], int, float]] = []

    to_sess_tokens = [_replay.estimate(p.to_owned_text) for p in ordered if p.to_owned_text]
    pairs_to_div = pairs_to_first = 0
    strict_to_tok = upper_to_tok = 0
    strict_to_u = upper_to_u = 0.0

    for p in ordered:
        key = (p.model_hash, p.is_subagent)
        prev = last_by_key.get(key)
        gap_s: Optional[float] = None
        if prev is not None and p.first_ts is not None and prev.last_ts is not None:
            raw_gap = p.first_ts - prev.last_ts
            if raw_gap >= 0.0:
                gap_s = raw_gap
        is_warm = (gap_s is not None and gap_s <= TTL_1H_SECONDS)
        if is_warm and prev is not None and p.first_cache_write_total > 0:
            warm_pairs += 1
            same_cwd = bool(p.cwd_hash and prev.cwd_hash and p.cwd_hash == prev.cwd_hash)
            if same_cwd:
                warm_same_cwd += 1
            else:
                warm_cross_cwd += 1
            warm_write_tok += p.first_cache_write_total
            warm_write_u += p.first_write_units
            warm_cr_tok += p.first_cache_read
            if p.first_cache_read == 0:
                warm_zero_cr += 1
            else:
                warm_partial_cr += 1

            cause, lcp_tok, pre_h, to_div, to_first, after_to_tok, mcp_cls, mcp_late = _compare_pair(p, prev)
            lcp_tokens_list.append(lcp_tok)
            pre_div_hashes.add(pre_h)
            row = cause_stats[cause]
            row["pairs"] += 1
            row["write_tokens"] += p.first_cache_write_total
            row["write_units"] += p.first_write_units

            if mcp_cls is not None:
                mrow = mcp_stats[mcp_cls]
                mrow["pairs"] += 1
                mrow["write_tokens"] += p.first_cache_write_total
                mrow["write_units"] += p.first_write_units
                if mcp_cls == "mcp_different_server_set":
                    if same_cwd:
                        mrow["same_cwd_pairs"] += 1
                    else:
                        mrow["cross_cwd_pairs"] += 1
                    if mcp_late:
                        mrow["late_connect_involved_pairs"] += 1
            elif cause == "identical_captured_prefix":
                isc = _mcp.classify_identical_prefix_rewrite(p, prev)
                irow = ident_stats[isc]
                irow["pairs"] += 1
                irow["write_tokens"] += p.first_cache_write_total
                irow["write_units"] += p.first_write_units

            save_mult = max(0.0, p.first_write_mult - MULT_READ)
            if to_div:
                pairs_to_div += 1
                upper_to_tok += p.first_cache_write_total
                upper_to_u += p.first_cache_write_total * save_mult
            if to_first:
                pairs_to_first += 1
                savable = min(p.first_cache_write_total, after_to_tok) if after_to_tok > 0 else p.first_cache_write_total
                strict_to_tok += savable
                strict_to_u += savable * save_mult
        elif p.first_cache_write_total > 0:
            cold_records.append((gap_s, p.first_cache_write_total, p.first_write_units))

        if p.last_ts is not None:
            if prev is None or prev.last_ts is None or p.last_ts >= prev.last_ts:
                last_by_key[key] = p

    for row in cause_stats.values():
        row["pct_of_warm_pairs"] = round(row["pairs"] * 100.0 / warm_pairs, 2) if warm_pairs else 0.0
        row["pct_of_bill"] = round(row["write_units"] * 100.0 / ref_total, 4) if ref_total else 0.0
        row["write_units"] = round(row["write_units"], 2)

    mcp_tot_pairs = cause_stats["mcp_list_order_only"]["pairs"] + cause_stats["mcp_list_content"]["pairs"]
    mcp_tot_tok = cause_stats["mcp_list_order_only"]["write_tokens"] + cause_stats["mcp_list_content"]["write_tokens"]
    mcp_tot_u = sum(r["write_units"] for r in mcp_stats.values())
    mcp_reconciled = (
        sum(r["pairs"] for r in mcp_stats.values()) == mcp_tot_pairs
        and sum(r["write_tokens"] for r in mcp_stats.values()) == mcp_tot_tok
    )
    for mrow in mcp_stats.values():
        mrow["pct_of_mcp_pairs"] = round(mrow["pairs"] * 100.0 / mcp_tot_pairs, 2) if mcp_tot_pairs else 0.0
        mrow["pct_of_bill"] = round(mrow["write_units"] * 100.0 / ref_total, 4) if ref_total else 0.0
        mrow["write_units"] = round(mrow["write_units"], 2)
    mcp_breakdown: dict[str, Any] = {
        "reconciliation_ok": mcp_reconciled,
        "total_mcp_pairs": mcp_tot_pairs,
        "total_mcp_write_tokens": mcp_tot_tok,
        "total_mcp_write_units": round(mcp_tot_u, 2),
        "total_mcp_pct_of_bill": round(mcp_tot_u * 100.0 / ref_total, 4) if ref_total else 0.0,
        "sessions_with_late_mcp_connect": sum(1 for p in ordered if p.mcp_snapshot.late_added_servers),
        "sessions_with_init_failed_mcp": sum(1 for p in ordered if p.mcp_snapshot.init_failed_mcp_count > 0),
    }
    mcp_breakdown.update(mcp_stats)

    ident_tot_pairs = cause_stats["identical_captured_prefix"]["pairs"]
    ident_tot_tok = cause_stats["identical_captured_prefix"]["write_tokens"]
    ident_tot_u = sum(r["write_units"] for r in ident_stats.values())
    ident_reconciled = (
        sum(r["pairs"] for r in ident_stats.values()) == ident_tot_pairs
        and sum(r["write_tokens"] for r in ident_stats.values()) == ident_tot_tok
    )
    for irow in ident_stats.values():
        irow["pct_of_identical_pairs"] = round(irow["pairs"] * 100.0 / ident_tot_pairs, 2) if ident_tot_pairs else 0.0
        irow["pct_of_bill"] = round(irow["write_units"] * 100.0 / ref_total, 4) if ref_total else 0.0
        irow["write_units"] = round(irow["write_units"], 2)
    identical_breakdown: dict[str, Any] = {
        "reconciliation_ok": ident_reconciled,
        "total_identical_pairs": ident_tot_pairs,
        "total_write_tokens": ident_tot_tok,
        "total_write_units": round(ident_tot_u, 2),
        "pct_of_bill": round(ident_tot_u * 100.0 / ref_total, 4) if ref_total else 0.0,
    }
    identical_breakdown.update(ident_stats)
    cold_summary = _mcp.summarize_cold_first_requests(cold_records, ref_total)

    warm_total_cached = warm_write_tok + warm_cr_tok
    return {
        "first_request_summary": {
            "total_claude_first_requests": total_first,
            "first_requests_with_write": len(with_write),
            "first_request_write_tokens": first_write_tok,
            "first_request_write_units": round(first_write_u, 2),
            "first_request_write_pct_of_bill": round(first_write_u * 100.0 / ref_total, 4) if ref_total else 0.0,
            "first_request_write_tokens_median": int(round(statistics.median(write_tok_list))) if write_tok_list else 0,
            "first_request_write_tokens_mean": round(first_write_tok / float(len(with_write)), 1) if with_write else 0.0,
            "warm_predecessor_pairs_within_1h": warm_pairs,
            "warm_predecessor_same_cwd_within_1h": warm_same_cwd,
            "warm_predecessor_cross_cwd_within_1h": warm_cross_cwd,
            "warm_predecessor_write_tokens": warm_write_tok,
            "warm_predecessor_write_units": round(warm_write_u, 2),
            "warm_predecessor_write_pct_of_bill": round(warm_write_u * 100.0 / ref_total, 4) if ref_total else 0.0,
            "warm_predecessor_zero_cache_read": warm_zero_cr,
            "warm_predecessor_partial_cache_read": warm_partial_cr,
            "warm_predecessor_cache_read_tokens": warm_cr_tok,
            "warm_predecessor_cache_read_share_pct": round(warm_cr_tok * 100.0 / warm_total_cached, 2) if warm_total_cached else 0.0,
        },
        "cold_first_requests_summary": cold_summary,
        "prefix_identity_lifetimes": {
            "sessions_with_captured_prefix_text": len(captured),
            "distinct_full_prefix_hashes": len(cluster_times),
            "identical_prefix_clusters_ge_2": len(lifetimes_min),
            "identical_prefix_lifetime_median_min": round(statistics.median(lifetimes_min), 2) if lifetimes_min else 0.0,
            "identical_prefix_lifetime_max_min": round(max(lifetimes_min), 2) if lifetimes_min else 0.0,
            "identical_prefix_consecutive_run_median": round(statistics.median(consecutive_runs), 2) if consecutive_runs else 0.0,
            "lcp_before_divergence_median_tokens": int(round(statistics.median(lcp_tokens_list))) if lcp_tokens_list else 0,
            "lcp_before_divergence_mean_tokens": round(sum(lcp_tokens_list) / float(len(lcp_tokens_list)), 1) if lcp_tokens_list else 0.0,
            "distinct_pre_divergence_hashes": len(pre_div_hashes),
        },
        "early_divergence_causes": cause_stats,
        "mcp_divergence_breakdown": mcp_breakdown,
        "identical_prefix_rewrites": identical_breakdown,
        "to_owned_injection_ceiling": {
            "sessions_with_to_prefix_content": len(to_sess_tokens),
            "to_prefix_tokens_median": int(round(statistics.median(to_sess_tokens))) if to_sess_tokens else 0,
            "to_prefix_tokens_total": sum(to_sess_tokens),
            "pairs_with_to_divergence": pairs_to_div,
            "pairs_where_to_is_first_divergence": pairs_to_first,
            "strict_to_ceiling_tokens": strict_to_tok,
            "strict_to_ceiling_units": round(strict_to_u, 2),
            "strict_to_ceiling_pct_of_bill": round(strict_to_u * 100.0 / ref_total, 4) if ref_total else 0.0,
            "upper_bound_to_involved_tokens": upper_to_tok,
            "upper_bound_to_involved_units": round(upper_to_u, 2),
            "upper_bound_to_involved_pct_of_bill": round(upper_to_u * 100.0 / ref_total, 4) if ref_total else 0.0,
        },
    }
