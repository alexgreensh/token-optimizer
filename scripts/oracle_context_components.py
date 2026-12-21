#!/usr/bin/env python3
"""Decompose cached-context residual into disjoint carried components (aggregates only).

Attributes carried cached reads across observable_thinking, opaque_reasoning
(metadata-only, never converted into invented token counts), reminder_occurrences,
developer_system_tool_schemas, compaction_summaries, inherited_history,
serialized_envelopes, visible conversation/tool buckets, and unknown.

Reports first-request residual versus within-epoch growth, by runtime and
context band, exposing signed overestimation before clipping. Preserves
oracle_workload_billing byte-for-byte. Compatible with Python 3.9 and
isolated stdlib-only invocation (`python3 -I -S -B`).
"""

from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import dataclass, field
import hashlib
import json
from pathlib import Path
import re
import sys
from typing import Any, Optional

_SCRIPTS_DIR = Path(__file__).resolve().parent

try:
    from scripts import bench_replay as _replay
    from scripts import oracle_workload_billing as _billing
    from scripts import oracle_workload_format as _fmt
    from scripts import oracle_workload_parse as _parse
    from scripts import oracle_workload_session as _sess
except ImportError:
    if str(_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(_SCRIPTS_DIR))
    import bench_replay as _replay
    import oracle_workload_billing as _billing
    import oracle_workload_format as _fmt
    import oracle_workload_parse as _parse
    import oracle_workload_session as _sess

COMPONENT_BUCKETS: tuple[str, ...] = (
    "observable_thinking",
    "opaque_reasoning",
    "reminder_occurrences",
    "developer_system_tool_schemas",
    "compaction_summaries",
    "inherited_history",
    "serialized_envelopes",
    "user",
    "assistant_text",
    "tool_calls",
    "tool_results",
    "unknown",
)

DIRECT_CARRIED_BUCKETS: tuple[str, ...] = (
    "observable_thinking",
    "reminder_occurrences",
    "developer_system_tool_schemas",
    "compaction_summaries",
    "serialized_envelopes",
    "user",
    "assistant_text",
    "tool_calls",
    "tool_results",
)

LEGACY_SIX_BUCKETS: tuple[str, ...] = (
    "developer_system_tool_schemas",
    "reminder_occurrences",
    "user",
    "assistant_text",
    "tool_calls",
    "tool_results",
)

_ENVELOPE_BASE_TOKENS = 6
_CODEX_WRAPPER_RE = re.compile(
    r"^(?:Chunk ID:[^\n]*\n|Wall time:[^\n]*\n|Exit code[^\n]*\n|"
    r"Process exited with code[^\n]*\n|Original token count:[^\n]*\n)+Output:\n"
)

ALLOWED_REPORT_STRINGS: frozenset[str] = frozenset({
    "schema_version", "aggregates_only", "corpus", "sessions", "sessions_by_runtime",
    "requests_with_cache_read", "total_cache_read_tokens", "full_compactions",
    "partial_evictions", "claude", "codex", "unknown",
    "components", "tokens", "mean_per_request", "pct_of_cache_read",
    "raw_carried_tokens", "reconciled_tokens",
    "observable_thinking", "opaque_reasoning", "reminder_occurrences",
    "developer_system_tool_schemas", "compaction_summaries", "inherited_history",
    "serialized_envelopes", "user", "assistant_text", "tool_calls", "tool_results",
    "opaque_reasoning_telemetry", "opaque_blocks", "opaque_bytes", "invented_tokens",
    "reminder_telemetry", "occurrence_count", "duplicate_occurrence_count",
    "metadata_dedup_telemetry", "unique_schema_pieces", "duplicate_schema_pieces",
    "duplicate_schema_tokens_skipped",
    "reconciliation", "measured_cache_read_tokens", "direct_estimated_tokens",
    "estimated_with_inherited_tokens", "signed_residual_before_clipping",
    "positive_deficit_before_clipping", "overestimation_before_clipping",
    "overestimated_requests", "after_inherited_signed_residual",
    "after_inherited_overestimation", "after_inherited_unknown_tokens",
    "first_request_vs_growth", "first_request_in_session", "first_request_in_epoch",
    "within_epoch_growth", "requests", "measured_cache_read", "direct_estimated",
    "signed_residual", "positive_residual", "overestimation",
    "measured_cache_read_delta", "legacy_residual_growth_tokens",
    "observable_thinking_growth_tokens", "envelope_growth_tokens",
    "reminder_growth_tokens", "summary_growth_tokens", "schema_growth_tokens",
    "thinking_share_of_residual_growth_pct", "reasoning_hypothesis_status",
    "supported", "killed", "insufficient_growth",
    "by_runtime", "by_context_band",
    "0_to_50k", "50k_to_150k", "150k_to_250k", "250k_to_500k", "500k_plus",
    "privacy_self_check", "passed",
})


def _ctx_band(full_input: int) -> str:
    for name, lo, hi in _billing.CONTEXT_SIZE_BUCKETS:
        if full_input >= lo and (hi is None or full_input < hi):
            return name
    return _billing.CONTEXT_SIZE_BUCKETS[-1][0]


def _content_hash(text: str) -> str:
    return hashlib.sha256(text.strip().encode("utf-8", errors="replace")).hexdigest()


def _estimate_envelope_tokens(kind: str, extra_len: int = 0) -> int:
    # Deterministic JSON/wrapper framing cost (role/type/id fields).
    return _ENVELOPE_BASE_TOKENS + (extra_len // 16)


@dataclass
class ComponentRequestSnapshot:
    req_index: int
    runtime: str
    epoch_full: int
    epoch_any: int
    has_usage: bool
    full_input: int
    cache_read: int
    direct_buckets: dict[str, int]
    opaque_blocks_delta: int
    opaque_bytes_delta: int
    reminder_occ_delta: int
    reminder_dup_delta: int


class ComponentObserver:
    """Single-pass in-memory observer tracking carried context components per request."""

    def __init__(self) -> None:
        self.snapshots: dict[int, ComponentRequestSnapshot] = {}
        self.carried: dict[str, int] = {k: 0 for k in DIRECT_CARRIED_BUCKETS}
        self.schema_hashes: set[str] = set()
        self.reminder_hashes: set[str] = set()
        self.unique_schema_pieces: int = 0
        self.duplicate_schema_pieces: int = 0
        self.duplicate_schema_tokens_skipped: int = 0
        self.opaque_blocks_total: int = 0
        self.opaque_bytes_total: int = 0
        self.reminder_occurrences_total: int = 0
        self.reminder_duplicates_total: int = 0
        self._pending_opaque_blocks: int = 0
        self._pending_opaque_bytes: int = 0
        self._pending_rem_occ: int = 0
        self._pending_rem_dup: int = 0
        self._pending_summary_tok: int = 0
        self._pending_summary_env: int = 0
        self._deferred_req_id: Optional[str] = None
        self._deferred_delta: dict[str, int] = {k: 0 for k in DIRECT_CARRIED_BUCKETS}
        self._prev_codex_compacted: bool = False

    def _flush_deferred(self) -> None:
        if self._deferred_req_id is not None:
            for k, v in self._deferred_delta.items():
                if v:
                    self.carried[k] += v
                    self._deferred_delta[k] = 0
            self._deferred_req_id = None

    def _add_schema_piece(self, value: Any) -> None:
        sized = _replay.size_content(value)
        if sized.total_tokens <= 0:
            return
        norm = sized.clean_text.strip() or f"media:{sized.media_blocks}:{sized.media_tokens}"
        tok = sized.total_tokens
        h = _content_hash(norm)
        if h in self.schema_hashes:
            self.duplicate_schema_pieces += 1
            self.duplicate_schema_tokens_skipped += tok
            return
        self.schema_hashes.add(h)
        self.unique_schema_pieces += 1
        self.carried["developer_system_tool_schemas"] += tok

    def _add_reminder_piece(self, value: Any) -> None:
        sized = _replay.size_content(value)
        if sized.total_tokens <= 0:
            return
        norm = sized.clean_text.strip() or f"media:{sized.media_blocks}:{sized.media_tokens}"
        tok = sized.total_tokens
        h = _content_hash(norm)
        self.reminder_occurrences_total += 1
        self._pending_rem_occ += 1
        if h in self.reminder_hashes:
            self.reminder_duplicates_total += 1
            self._pending_rem_dup += 1
        else:
            self.reminder_hashes.add(h)
        # Reminders are carried each time they appear in the transcript history.
        self.carried["reminder_occurrences"] += tok

    def _record_opaque(self, raw_data: Any) -> None:
        # NEVER convert encrypted/redacted bytes into invented token counts!
        if isinstance(raw_data, str):
            nbytes = len(raw_data.encode("utf-8", errors="replace"))
        elif isinstance(raw_data, (bytes, bytearray)):
            nbytes = len(raw_data)
        else:
            nbytes = len(json.dumps(raw_data, ensure_ascii=False, default=str).encode("utf-8", errors="replace"))
        self.opaque_blocks_total += 1
        self.opaque_bytes_total += nbytes
        self._pending_opaque_blocks += 1
        self._pending_opaque_bytes += nbytes

    def _reset_epoch_carried(self) -> None:
        # Schema/system definitions persist across compaction; conversation history resets.
        for k in (
            "observable_thinking",
            "reminder_occurrences",
            "compaction_summaries",
            "serialized_envelopes",
            "user",
            "assistant_text",
            "tool_calls",
            "tool_results",
        ):
            self.carried[k] = 0
            self._deferred_delta[k] = 0
        self._deferred_req_id = None

    def on_boundary(self, btype: str, epoch_full: int, epoch_any: int) -> None:
        if btype == "full_compaction":
            self._reset_epoch_carried()
            if self._pending_summary_tok > 0:
                self.carried["compaction_summaries"] += self._pending_summary_tok
                self.carried["serialized_envelopes"] += self._pending_summary_env
                self._pending_summary_tok = 0
                self._pending_summary_env = 0

    def on_row(self, row: dict[str, Any], raw_line: str, line_no: int, session_cwd: str) -> None:
        self._pending_summary_tok = 0
        self._pending_summary_env = 0
        rtype = row.get("type")
        cur_asst_req_id: Optional[str] = None
        if rtype == "assistant":
            msg_tmp = row.get("message") if isinstance(row.get("message"), dict) else {}
            rid = row.get("requestId") or msg_tmp.get("id")
            cur_asst_req_id = rid if isinstance(rid, str) and rid else f"__line_{line_no}"
        if cur_asst_req_id != self._deferred_req_id:
            self._flush_deferred()
        payload = row.get("payload") if isinstance(row.get("payload"), dict) else None

        # 1. Developer / system / tool schemas (Claude & Codex).
        if rtype == "attachment" and isinstance(row.get("attachment"), dict):
            a = row["attachment"]
            atype = a.get("type")
            field_map = {
                "skill_listing": "content",
                "deferred_tools_delta": "addedLines",
                "mcp_instructions_delta": "addedBlocks",
                "agent_listing_delta": "addedLines",
            }
            if atype in field_map:
                self._add_schema_piece(_replay.render(a.get(field_map[atype], "")))
                if atype == "deferred_tools_delta":
                    for item in a.get("surfacedDefinitions") or []:
                        if isinstance(item, dict) and item.get("definition"):
                            self._add_schema_piece(_replay.render(item["definition"]))
            elif atype == "instructions":
                for item in a.get("files") or []:
                    if isinstance(item, dict) and item.get("content"):
                        self._add_schema_piece(_replay.render(item["content"]))
            elif atype == "hook_additional_context" and a.get("content"):
                txt = _replay.render(a["content"])
                if a.get("hookEvent") == "SessionStart":
                    self._add_schema_piece(txt)
                else:
                    self._add_reminder_piece(txt)
        elif rtype == "system" and row.get("subtype") == "init":
            for fld in ("system", "system_prompt", "tools"):
                if row.get(fld):
                    self._add_schema_piece(_replay.render(row[fld]))
        elif rtype in ("session_meta", "turn_context") and payload:
            for fld in ("base_instructions", "developer_instructions", "tools"):
                if payload.get(fld):
                    self._add_schema_piece(_replay.render(payload[fld]))

        if rtype in ("assistant", "user", "session_meta") and isinstance(row.get("tools"), list) and row["tools"]:
            self._add_schema_piece(_replay.render(row["tools"]))
        if rtype != "system" and isinstance(row.get("system"), (str, list)) and row["system"]:
            self._add_schema_piece(_replay.render(row["system"]))

        # 2. Compaction summaries (Claude isCompactSummary and Codex compacted payload).
        if rtype == "compacted":
            self._prev_codex_compacted = True
            if payload:
                s_sum = _replay.size_content(
                    payload.get("summary") or payload.get("replacement_history")
                    or payload.get("message") or payload.get("content") or ""
                )
                if s_sum.total_tokens > 0:
                    tok = s_sum.total_tokens
                    env = _estimate_envelope_tokens("compacted")
                    self._pending_summary_tok = tok
                    self._pending_summary_env = env
                    self.carried["compaction_summaries"] += tok
                    self.carried["serialized_envelopes"] += env
            return
        self._prev_codex_compacted = False

        if row.get("isCompactSummary") is True and rtype != "system" and isinstance(row.get("message"), dict):
            s_sum = _replay.size_content(row["message"].get("content", ""))
            if s_sum.total_tokens > 0:
                tok = s_sum.total_tokens
                env = _estimate_envelope_tokens("compact_summary")
                self._pending_summary_tok = tok
                self._pending_summary_env = env
                self.carried["compaction_summaries"] += tok
                self.carried["serialized_envelopes"] += env
            return

        # 3. Claude user messages (clean user text vs embedded <system-reminder> occurrences).
        if rtype == "user" and isinstance(row.get("message"), dict):
            ucontent = row["message"].get("content")
            if isinstance(ucontent, str) and ucontent:
                clean_u, rem_u = _parse.split_embedded_reminders(ucontent)
                if clean_u:
                    self.carried["user"] += _replay.estimate_billed(clean_u)
                    self.carried["serialized_envelopes"] += _estimate_envelope_tokens("user")
                if rem_u:
                    for match in _parse._SYS_REMINDER_ANY_RE.findall(ucontent):
                        self._add_reminder_piece(match)
            elif isinstance(ucontent, list):
                for blk in ucontent:
                    if not isinstance(blk, dict):
                        continue
                    if blk.get("type") == "text":
                        raw_t = str(blk.get("text") or "")
                        clean_u, rem_u = _parse.split_embedded_reminders(raw_t)
                        if clean_u:
                            self.carried["user"] += _replay.estimate_billed(clean_u)
                            self.carried["serialized_envelopes"] += _estimate_envelope_tokens("user")
                        if rem_u:
                            for match in _parse._SYS_REMINDER_ANY_RE.findall(raw_t):
                                self._add_reminder_piece(match)
                    elif _replay.is_media_block(blk):
                        self.carried["user"] += _replay.estimate_billed(blk)
                        self.carried["serialized_envelopes"] += _estimate_envelope_tokens("user")

        # 4. Claude assistant messages (text, thinking, redacted_thinking, tool_use).
        # Deferred until after this request's snapshot so request k's own output
        # is attributed to request k+1's carried cache_read, matching oracle_workload_session.
        elif rtype == "assistant" and isinstance(row.get("message"), dict):
            self._deferred_req_id = cur_asst_req_id
            acontent = row["message"].get("content")
            if isinstance(acontent, list):
                for blk in acontent:
                    if not isinstance(blk, dict):
                        continue
                    bkind = blk.get("type")
                    if bkind == "text" and isinstance(blk.get("text"), str):
                        self._deferred_delta["assistant_text"] += _replay.estimate_billed(blk["text"])
                        self._deferred_delta["serialized_envelopes"] += _estimate_envelope_tokens("assistant_text")
                    elif bkind == "thinking":
                        t_txt = blk.get("thinking") if isinstance(blk.get("thinking"), str) else blk.get("text")
                        if isinstance(t_txt, str) and t_txt:
                            self._deferred_delta["observable_thinking"] += _replay.estimate_billed(t_txt)
                            self._deferred_delta["serialized_envelopes"] += _estimate_envelope_tokens("thinking")
                    elif bkind == "redacted_thinking":
                        self._record_opaque(blk.get("data") or "")
                        self._deferred_delta["serialized_envelopes"] += _estimate_envelope_tokens("redacted_thinking")
                    elif bkind == "tool_use":
                        name = str(blk.get("name") or "")
                        tid = str(blk.get("id") or "")
                        self._deferred_delta["tool_calls"] += _replay.estimate_billed(blk.get("input", {}))
                        self._deferred_delta["serialized_envelopes"] += _estimate_envelope_tokens("tool_use", len(name) + len(tid))

        # 5. Codex response_item rows (developer messages, reasoning, encrypted_content, messages, calls).
        elif rtype == "response_item" and payload:
            ptype = payload.get("type")
            if ptype == "reasoning":
                # Observable summary/content text vs opaque encrypted_content.
                summary_items = payload.get("summary")
                if isinstance(summary_items, list):
                    for sblk in summary_items:
                        s_r = _replay.size_content(sblk)
                        if s_r.total_tokens > 0:
                            self.carried["observable_thinking"] += s_r.total_tokens
                            self.carried["serialized_envelopes"] += _estimate_envelope_tokens("reasoning_summary")
                elif isinstance(summary_items, str) and summary_items.strip():
                    self.carried["observable_thinking"] += _replay.estimate_billed(summary_items)
                    self.carried["serialized_envelopes"] += _estimate_envelope_tokens("reasoning_summary")
                content_items = payload.get("content")
                if content_items:
                    s_c = _replay.size_content(content_items)
                    if s_c.total_tokens > 0:
                        self.carried["observable_thinking"] += s_c.total_tokens
                enc = payload.get("encrypted_content")
                if enc:
                    self._record_opaque(enc)
                    self.carried["serialized_envelopes"] += _estimate_envelope_tokens("reasoning_encrypted")
            elif ptype == "message":
                role = payload.get("role")
                raw_c = payload.get("content", "")
                msized = _replay.size_content(raw_c)
                if role in ("developer", "system"):
                    self._add_schema_piece(raw_c)
                    self.carried["serialized_envelopes"] += _estimate_envelope_tokens("developer")
                elif role == "assistant":
                    self.carried["assistant_text"] += msized.total_tokens
                    self.carried["serialized_envelopes"] += _estimate_envelope_tokens("assistant")
                elif role == "user":
                    stripped = msized.clean_text.strip()
                    if stripped.startswith(_parse._INJECTED_CODEX_PREFIXES):
                        self._add_reminder_piece(raw_c)
                        self.carried["serialized_envelopes"] += _estimate_envelope_tokens("codex_inj")
                    elif msized.total_tokens > 0:
                        self.carried["user"] += msized.total_tokens
                        self.carried["serialized_envelopes"] += _estimate_envelope_tokens("user")
            elif ptype in ("function_call", "custom_tool_call", "local_shell_call"):
                name = str(payload.get("name") or ptype)
                cid = str(payload.get("call_id") or payload.get("id") or "")
                self.carried["tool_calls"] += _replay.estimate_billed(
                    payload.get("arguments") or payload.get("input") or payload.get("action") or ""
                )
                self.carried["serialized_envelopes"] += _estimate_envelope_tokens("codex_call", len(name) + len(cid))

    def on_tool_result(
        self,
        host: str,
        key: str,
        call: Any,
        raw: str,
        rec_call: Any,
        batch_id: int,
        row: dict[str, Any],
    ) -> None:
        args = getattr(call, "args", None) if isinstance(getattr(call, "args", None), dict) else None
        res_ext = ""
        if args:
            fp_arg = args.get("file_path") or args.get("path")
            if isinstance(fp_arg, str) and fp_arg:
                res_ext = Path(fp_arg).suffix.lower()
        sized = _replay.size_content(getattr(call, "result", raw), ext=res_ext, args=args)
        clean_res, rem_res = _parse.strip_system_reminder(sized.clean_text)
        wrapper_tok = 0
        m_wrap = _CODEX_WRAPPER_RE.match(clean_res)
        if m_wrap:
            wrapper_tok = _replay.estimate(m_wrap.group(0))
            body_res = clean_res[m_wrap.end():]
        else:
            body_res = clean_res
        body_tok = (_replay.estimate(body_res) if body_res.strip() else 0) + sized.media_tokens
        self.carried["tool_results"] += body_tok
        self.carried["serialized_envelopes"] += _estimate_envelope_tokens("tool_result", len(key)) + wrapper_tok
        if rem_res:
            for match in _parse._SYS_REMINDER_ANY_RE.findall(rem_res):
                self._add_reminder_piece(match)

    def on_request_created(self, rec: _billing.RequestRecord, row: dict[str, Any], pending: dict[str, Any]) -> None:
        self.snapshots[rec.req_index] = ComponentRequestSnapshot(
            req_index=rec.req_index,
            runtime=rec.runtime,
            epoch_full=rec.epoch_full,
            epoch_any=rec.epoch_any,
            has_usage=rec.has_usage,
            full_input=rec.full_input,
            cache_read=rec.cache_read,
            direct_buckets=dict(self.carried),
            opaque_blocks_delta=self._pending_opaque_blocks,
            opaque_bytes_delta=self._pending_opaque_bytes,
            reminder_occ_delta=self._pending_rem_occ,
            reminder_dup_delta=self._pending_rem_dup,
        )
        self._pending_opaque_blocks = 0
        self._pending_opaque_bytes = 0
        self._pending_rem_occ = 0
        self._pending_rem_dup = 0

    def on_request_updated(self, rec: _billing.RequestRecord, row: dict[str, Any], pending: dict[str, Any]) -> None:
        snap = self.snapshots.get(rec.req_index)
        if snap is None:
            self.on_request_created(rec, row, pending)
            return
        snap.has_usage = rec.has_usage
        snap.full_input = rec.full_input
        snap.cache_read = rec.cache_read


def _empty_bucket_acc() -> dict[str, Any]:
    return {
        "requests": 0,
        "measured_cr": 0,
        "raw_carried": Counter(),
        "reconciled": Counter(),
        "direct_estimated": 0,
        "est_with_inherited": 0,
        "signed_residual": 0,
        "pos_deficit": 0,
        "overest_before_clip": 0,
        "overest_reqs": 0,
        "after_inh_signed": 0,
        "after_inh_overest": 0,
        "after_inh_unknown": 0,
    }


def _accumulate_request(
    acc: dict[str, Any],
    cr: int,
    direct: dict[str, int],
    inherited: int,
) -> None:
    acc["requests"] += 1
    acc["measured_cr"] += cr
    direct_sum = sum(direct.values())
    acc["direct_estimated"] += direct_sum
    signed_direct = cr - direct_sum
    acc["signed_residual"] += signed_direct
    if signed_direct > 0:
        acc["pos_deficit"] += signed_direct
    elif signed_direct < 0:
        acc["overest_before_clip"] += -signed_direct
        acc["overest_reqs"] += 1

    with_inh = dict(direct)
    with_inh["opaque_reasoning"] = 0
    with_inh["inherited_history"] = inherited
    est_tot = direct_sum + inherited
    acc["est_with_inherited"] += est_tot
    for k, v in with_inh.items():
        acc["raw_carried"][k] += v

    signed_after = cr - est_tot
    acc["after_inh_signed"] += signed_after
    if signed_after < 0:
        acc["after_inh_overest"] += -signed_after
        alloc = _billing._allocate_proportional(with_inh, cr)
        for k, v in alloc.items():
            acc["reconciled"][k] += v
    else:
        for k, v in with_inh.items():
            acc["reconciled"][k] += v
        acc["reconciled"]["unknown"] += signed_after
        acc["after_inh_unknown"] += signed_after


def _finalize_group(acc: dict[str, Any]) -> dict[str, Any]:
    reqs = acc["requests"]
    tot_cr = acc["measured_cr"]
    comps = {}
    for k in COMPONENT_BUCKETS:
        rec_tok = int(acc["reconciled"][k])
        raw_tok = 0 if k == "unknown" else int(acc["raw_carried"][k])
        comps[k] = {
            "raw_carried_tokens": raw_tok,
            "reconciled_tokens": rec_tok,
            "mean_per_request": round(rec_tok / reqs, 2) if reqs > 0 else 0.0,
            "pct_of_cache_read": round(rec_tok * 100.0 / tot_cr, 2) if tot_cr > 0 else 0.0,
        }
    return {
        "requests": reqs,
        "measured_cache_read_tokens": tot_cr,
        "direct_estimated_tokens": acc["direct_estimated"],
        "estimated_with_inherited_tokens": acc["est_with_inherited"],
        "signed_residual_before_clipping": acc["signed_residual"],
        "positive_deficit_before_clipping": acc["pos_deficit"],
        "overestimation_before_clipping": acc["overest_before_clip"],
        "overestimated_requests": acc["overest_reqs"],
        "after_inherited_signed_residual": acc["after_inh_signed"],
        "after_inherited_overestimation": acc["after_inh_overest"],
        "after_inherited_unknown_tokens": acc["after_inh_unknown"],
        "components": comps,
    }


def analyze_context_components(folder: Path) -> tuple[dict[str, Any], list[Path]]:
    """Decompose cached reads into carried context components across all sessions in folder."""
    paths = list(_replay.exports(folder))
    if not paths:
        raise ValueError("no_transcripts")

    sessions_count = 0
    runtime_counts: Counter = Counter()
    full_compactions = 0
    partial_evictions = 0

    overall = _empty_bucket_acc()
    by_runtime: dict[str, dict[str, Any]] = {}
    by_band: dict[str, dict[str, Any]] = {name: _empty_bucket_acc() for name, _, _ in _billing.CONTEXT_SIZE_BUCKETS}

    first_sess_stats = {"requests": 0, "measured_cr": 0, "direct_est": 0, "signed_res": 0, "pos_res": 0, "overest": 0}
    first_ep_stats = {"requests": 0, "measured_cr": 0, "direct_est": 0, "signed_res": 0, "pos_res": 0, "overest": 0}
    growth_stats = {
        "requests": 0,
        "cr_delta": 0,
        "legacy_res_growth": 0,
        "thinking_growth": 0,
        "envelope_growth": 0,
        "reminder_growth": 0,
        "summary_growth": 0,
        "schema_growth": 0,
    }

    opaque_blocks = 0
    opaque_bytes = 0
    rem_occ = 0
    rem_dup = 0
    uniq_schema = 0
    dup_schema = 0
    dup_schema_tok = 0

    for path in paths:
        obs = ComponentObserver()
        sess = _sess.parse_session(path, observer=obs)
        if not sess.calls and sess.counts["api_requests"] == 0:
            continue
        sessions_count += 1
        rt = sess.runtime or "unknown"
        runtime_counts[rt] += 1
        full_compactions += sess.counts["full_compactions"]
        partial_evictions += sess.counts["partial_evictions"]

        opaque_blocks += obs.opaque_blocks_total
        opaque_bytes += obs.opaque_bytes_total
        rem_occ += obs.reminder_occurrences_total
        rem_dup += obs.reminder_duplicates_total
        uniq_schema += obs.unique_schema_pieces
        dup_schema += obs.duplicate_schema_pieces
        dup_schema_tok += obs.duplicate_schema_tokens_skipped

        snaps = [obs.snapshots[r.req_index] for r in sess.requests if r.req_index in obs.snapshots]
        cr_snaps = [s for s in snaps if s.has_usage and s.cache_read > 0]
        if not cr_snaps:
            continue

        seen_session_first = False
        cur_epoch: Optional[int] = None
        epoch_inherited = 0
        prev_in_epoch: Optional[ComponentRequestSnapshot] = None

        for snap in cr_snaps:
            is_new_epoch = (cur_epoch is None or snap.epoch_full != cur_epoch)
            direct_sum = sum(snap.direct_buckets.values())
            signed_direct = snap.cache_read - direct_sum

            if is_new_epoch:
                cur_epoch = snap.epoch_full
                # Positive unexplained residual at start of session/epoch represents
                # pre-existing / inherited history (e.g., truncated starting history or
                # unlogged Codex replacement history).
                epoch_inherited = max(0, signed_direct)
                prev_in_epoch = None

                first_ep_stats["requests"] += 1
                first_ep_stats["measured_cr"] += snap.cache_read
                first_ep_stats["direct_est"] += direct_sum
                first_ep_stats["signed_res"] += signed_direct
                if signed_direct > 0:
                    first_ep_stats["pos_res"] += signed_direct
                elif signed_direct < 0:
                    first_ep_stats["overest"] += -signed_direct

                if not seen_session_first:
                    seen_session_first = True
                    first_sess_stats["requests"] += 1
                    first_sess_stats["measured_cr"] += snap.cache_read
                    first_sess_stats["direct_est"] += direct_sum
                    first_sess_stats["signed_res"] += signed_direct
                    if signed_direct > 0:
                        first_sess_stats["pos_res"] += signed_direct
                    elif signed_direct < 0:
                        first_sess_stats["overest"] += -signed_direct
            elif prev_in_epoch is not None:
                d_cr = snap.cache_read - prev_in_epoch.cache_read
                d_legacy = sum(snap.direct_buckets[k] - prev_in_epoch.direct_buckets[k] for k in LEGACY_SIX_BUCKETS)
                d_legacy_res = d_cr - d_legacy
                growth_stats["requests"] += 1
                growth_stats["cr_delta"] += d_cr
                growth_stats["legacy_res_growth"] += d_legacy_res
                growth_stats["thinking_growth"] += snap.direct_buckets["observable_thinking"] - prev_in_epoch.direct_buckets["observable_thinking"]
                growth_stats["envelope_growth"] += snap.direct_buckets["serialized_envelopes"] - prev_in_epoch.direct_buckets["serialized_envelopes"]
                growth_stats["reminder_growth"] += snap.direct_buckets["reminder_occurrences"] - prev_in_epoch.direct_buckets["reminder_occurrences"]
                growth_stats["summary_growth"] += snap.direct_buckets["compaction_summaries"] - prev_in_epoch.direct_buckets["compaction_summaries"]
                growth_stats["schema_growth"] += snap.direct_buckets["developer_system_tool_schemas"] - prev_in_epoch.direct_buckets["developer_system_tool_schemas"]

            _accumulate_request(overall, snap.cache_read, snap.direct_buckets, epoch_inherited)
            rt_acc = by_runtime.setdefault(snap.runtime or "unknown", _empty_bucket_acc())
            _accumulate_request(rt_acc, snap.cache_read, snap.direct_buckets, epoch_inherited)
            band = _ctx_band(snap.full_input)
            _accumulate_request(by_band[band], snap.cache_read, snap.direct_buckets, epoch_inherited)
            prev_in_epoch = snap

    if sessions_count == 0:
        raise ValueError("no_nonempty_sessions")

    leg_res_growth = growth_stats["legacy_res_growth"]
    think_growth = growth_stats["thinking_growth"]
    if leg_res_growth > 0:
        think_share = round(think_growth * 100.0 / leg_res_growth, 2)
        reasoning_status = "supported" if think_share > 50.0 else "killed"
    else:
        think_share = 0.0
        reasoning_status = "insufficient_growth"

    overall_fin = _finalize_group(overall)
    report: dict[str, Any] = {
        "schema_version": 1,
        "aggregates_only": True,
        "corpus": {
            "sessions": sessions_count,
            "sessions_by_runtime": {k: runtime_counts[k] for k in sorted(runtime_counts)},
            "requests_with_cache_read": overall_fin["requests"],
            "total_cache_read_tokens": overall_fin["measured_cache_read_tokens"],
            "full_compactions": full_compactions,
            "partial_evictions": partial_evictions,
        },
        "components": overall_fin["components"],
        "opaque_reasoning_telemetry": {
            "opaque_blocks": opaque_blocks,
            "opaque_bytes": opaque_bytes,
            "invented_tokens": 0,
        },
        "reminder_telemetry": {
            "occurrence_count": rem_occ,
            "duplicate_occurrence_count": rem_dup,
        },
        "metadata_dedup_telemetry": {
            "unique_schema_pieces": uniq_schema,
            "duplicate_schema_pieces": dup_schema,
            "duplicate_schema_tokens_skipped": dup_schema_tok,
        },
        "reconciliation": {
            "measured_cache_read_tokens": overall_fin["measured_cache_read_tokens"],
            "direct_estimated_tokens": overall_fin["direct_estimated_tokens"],
            "estimated_with_inherited_tokens": overall_fin["estimated_with_inherited_tokens"],
            "signed_residual_before_clipping": overall_fin["signed_residual_before_clipping"],
            "positive_deficit_before_clipping": overall_fin["positive_deficit_before_clipping"],
            "overestimation_before_clipping": overall_fin["overestimation_before_clipping"],
            "overestimated_requests": overall_fin["overestimated_requests"],
            "after_inherited_signed_residual": overall_fin["after_inherited_signed_residual"],
            "after_inherited_overestimation": overall_fin["after_inherited_overestimation"],
            "after_inherited_unknown_tokens": overall_fin["after_inherited_unknown_tokens"],
        },
        "first_request_vs_growth": {
            "first_request_in_session": {
                "requests": first_sess_stats["requests"],
                "measured_cache_read": first_sess_stats["measured_cr"],
                "direct_estimated": first_sess_stats["direct_est"],
                "signed_residual": first_sess_stats["signed_res"],
                "positive_residual": first_sess_stats["pos_res"],
                "overestimation": first_sess_stats["overest"],
            },
            "first_request_in_epoch": {
                "requests": first_ep_stats["requests"],
                "measured_cache_read": first_ep_stats["measured_cr"],
                "direct_estimated": first_ep_stats["direct_est"],
                "signed_residual": first_ep_stats["signed_res"],
                "positive_residual": first_ep_stats["pos_res"],
                "overestimation": first_ep_stats["overest"],
            },
            "within_epoch_growth": {
                "requests": growth_stats["requests"],
                "measured_cache_read_delta": growth_stats["cr_delta"],
                "legacy_residual_growth_tokens": leg_res_growth,
                "observable_thinking_growth_tokens": think_growth,
                "envelope_growth_tokens": growth_stats["envelope_growth"],
                "reminder_growth_tokens": growth_stats["reminder_growth"],
                "summary_growth_tokens": growth_stats["summary_growth"],
                "schema_growth_tokens": growth_stats["schema_growth"],
                "thinking_share_of_residual_growth_pct": think_share,
                "reasoning_hypothesis_status": reasoning_status,
            },
        },
        "by_runtime": {k: _finalize_group(by_runtime[k]) for k in sorted(by_runtime)},
        "by_context_band": {name: _finalize_group(by_band[name]) for name, _, _ in _billing.CONTEXT_SIZE_BUCKETS},
        "privacy_self_check": "passed",
    }
    return report, paths


def format_components_report(report: dict[str, Any]) -> str:
    """Render privacy-safe human-readable summary with zero path separators."""
    c = report["corpus"]
    rec = report["reconciliation"]
    op = report["opaque_reasoning_telemetry"]
    fg = report["first_request_vs_growth"]
    gr = fg["within_epoch_growth"]
    lines = [
        "Context Components Attribution (aggregates only)",
        f"Corpus: sessions={c['sessions']} ({c['sessions_by_runtime']}), "
        f"requests_with_cache_read={c['requests_with_cache_read']}, "
        f"total_cache_read={c['total_cache_read_tokens']}, "
        f"full_compactions={c['full_compactions']}, partial_evictions={c['partial_evictions']}",
        "",
        "Carried Component Buckets (reconciled to measured cache_read)",
    ]
    for k in COMPONENT_BUCKETS:
        row = report["components"][k]
        lines.append(
            f"  {k:30} raw={row['raw_carried_tokens']:12} reconciled={row['reconciled_tokens']:12} "
            f"mean={row['mean_per_request']:9.2f} ({row['pct_of_cache_read']:5.2f}%)"
        )
    lines.extend([
        "",
        "Reconciliation Before Clipping",
        f"  measured={rec['measured_cache_read_tokens']}, direct_est={rec['direct_estimated_tokens']}, "
        f"signed_residual={rec['signed_residual_before_clipping']}, "
        f"pos_deficit={rec['positive_deficit_before_clipping']}, "
        f"overestimation={rec['overestimation_before_clipping']} (reqs={rec['overestimated_requests']})",
        f"  opaque_reasoning: blocks={op['opaque_blocks']}, bytes={op['opaque_bytes']}, invented_tokens={op['invented_tokens']}",
        "",
        "First-Request Residual vs Within-Epoch Growth",
        f"  first_session_req: reqs={fg['first_request_in_session']['requests']}, "
        f"cr={fg['first_request_in_session']['measured_cache_read']}, "
        f"signed_res={fg['first_request_in_session']['signed_residual']}",
        f"  first_epoch_req:   reqs={fg['first_request_in_epoch']['requests']}, "
        f"cr={fg['first_request_in_epoch']['measured_cache_read']}, "
        f"signed_res={fg['first_request_in_epoch']['signed_residual']}",
        f"  within_epoch_growth: reqs={gr['requests']}, cr_delta={gr['measured_cache_read_delta']}, "
        f"legacy_res_growth={gr['legacy_residual_growth_tokens']}, "
        f"thinking_growth={gr['observable_thinking_growth_tokens']} "
        f"({gr['thinking_share_of_residual_growth_pct']:.2f}%), "
        f"hypothesis={gr['reasoning_hypothesis_status']}",
        f"Privacy self-check: {report['privacy_self_check']}",
    ])
    return "\n".join(lines) + "\n"


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Privacy-safe context component residual attribution.")
    parser.add_argument("folder", type=Path, help="Approved exported transcript directory.")
    parser.add_argument("--aggregates-only", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    try:
        report, paths = analyze_context_components(args.folder)
        rendered = (json.dumps(report, indent=2, sort_keys=True) + "\n") if args.json else format_components_report(report)
        _fmt.privacy_self_check(
            rendered,
            report,
            paths,
            allowed_strings=ALLOWED_REPORT_STRINGS,
            check_short=True,
        )
    except _fmt.PrivacyCheckError:
        sys.stderr.write("oracle-context-components: privacy_self_check_failed\n")
        return 4
    except Exception:
        sys.stderr.write("oracle-context-components: evaluation_failed\n")
        return 2

    sys.stdout.write(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
