#!/usr/bin/env python3
"""Skeptical dissection of post-compaction file re-reads & honest option pricing.

Extends `scripts/oracle_postcompact_restore.py` with aggregates-only metrics:
  1. Host-billed per-event sizing (via `oracle_postcompact_rereads_sizing.py`:
     pixel formula or conservative vision/document tokens, never base64 length),
     with aggregate breakdowns by file type class (code, markdown, json, image,
     pdf, notebook, log, other) and result kind.
  2. Concentration (Pareto + leave-one-out `ex_top1_session` figures for raw
     re-reads and `combined_zero_loss_lever`).
  3. Pre-compaction recency: share of re-reads where the model had fully read
     the same file within the last N turns before compaction.
  4. Content byte-identity vs pre-compaction reads (including media payload
     hashes for images/PDFs) and actual post-compaction line utilization.
  5. Honest option pricing:
       - `unused_0pct` is NEVER priced as 100% avoidable; only replaced by a
         pre-compact working range or code outline, always pricing insist/widen.
       - `combined_zero_loss_lever` strictly dispatches over the explicit
         individual options so it can NEVER exceed the union of its parts.

Strictly aggregates-only; closed-set output strings; Python 3.9 stdlib only.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import math
from pathlib import Path
import re
import sys
from typing import Any, Mapping, Optional, Sequence

_SCRIPTS_DIR = Path(__file__).resolve().parent

try:
    from scripts import oracle_attachments_other_parts as _att_parts
    from scripts import oracle_postcompact_rereads_sizing as _sizing
    from scripts import oracle_savings_hunt_parts as _hunt
except ImportError:
    if str(_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(_SCRIPTS_DIR))
    import oracle_attachments_other_parts as _att_parts
    import oracle_postcompact_rereads_sizing as _sizing
    import oracle_savings_hunt_parts as _hunt

MULT_READ = _att_parts.MULT_READ
MULT_WRITE_1H = _att_parts.MULT_WRITE_1H
MULT_OUTPUT = _att_parts.MULT_OUTPUT

# Honest intervention pricing parameters (explicit, inspectable, conservative).
RETRY_OUTPUT_TOKENS = 80         # Assistant output tokens for retry / widen call
STEER_DENY_TOKENS = 140          # PreToolUse deny + working-range guidance
HOST_SKIP_DENY_TOKENS = 80       # PreToolUse deny pointing to host-restored file
RESTORE_HINT_TOKENS = 22         # Per-file working-range bullet in compact_restore
RANGE_PAD_LINES = 40             # Context padding around pre-compact working range
MIN_STEER_TOKENS = 2500          # Break-even size floor for PreToolUse steering
MIN_OUTLINE_TOKENS = 1500        # Floor for outline / codemap substitution
MAX_OUTLINE_TOKENS = 900         # Cap on outline tokens
OUTLINE_RATIO = 0.22             # Typical code outline ratio (bounded <= 0.33)
UNUSED_INSIST_WIDEN_RATE = 0.50  # Conservative widen/insist rate for unused_0pct
RECENT_PRECOMPACT_TURNS_N = 10   # Pre-compact full-read recency window (turns)

_CODEMAP_SUFFIXES = _sizing.CODEMAP_SUFFIXES
_CODE_SUFFIXES = _sizing.CODE_SUFFIXES
FILE_TYPE_CLASSES = _sizing.FILE_TYPE_CLASSES
RESULT_KINDS = _sizing.RESULT_KINDS
_LINE_REF_RE = re.compile(r"(?::|lines?\s+|L)(\d{1,6})(?:\s*[-–:]\s*L?(\d{1,6}))?", re.IGNORECASE)

SIZE_BUCKETS: tuple[tuple[str, int, Optional[int]], ...] = (
    ("lt_1k", 0, 1000),
    ("tok_1k_4k", 1000, 4000),
    ("tok_4k_16k", 4000, 16000),
    ("tok_16k_64k", 16000, 64000),
    ("tok_64k_plus", 64000, None),
)

TURN_BUCKETS: tuple[tuple[str, int, Optional[int]], ...] = (
    ("turns_0", 0, 1),
    ("turns_1_5", 1, 6),
    ("turns_6_20", 6, 21),
    ("turns_21_50", 21, 51),
    ("turns_51_plus", 51, None),
)

RECENCY_BUCKETS: tuple[str, ...] = (
    "within_5_turns",
    "within_10_turns",
    "within_20_turns",
    "older_full_read",
    "no_prior_full_read",
)

IDENTITY_CLASSES: tuple[str, ...] = (
    "host_already_restored_identical",
    "byte_identical_whole",
    "byte_identical_partial_overlap",
    "changed_after_session_edit",
    "changed_externally",
    "unverifiable",
)

UTILIZATION_BANDS: tuple[str, ...] = (
    "unused_0pct",
    "narrow_slice_lt15pct",
    "focused_region_15_40pct",
    "broad_40_75pct",
    "whole_file_75plus",
)

INDIVIDUAL_LEVERS: tuple[str, ...] = (
    "host_restored_skip",
    "restore_guided_ranged_read",
    "pretool_ranged_steer",
    "pretool_outline_substitute",
    "codemap_lookup",
)

OPTION_NAMES: tuple[str, ...] = (
    ("oracle_perfect_range",)
    + INDIVIDUAL_LEVERS
    + ("combined_zero_loss_lever",)
)

ALLOWED_REREAD_STRINGS: frozenset[str] = frozenset(
    {
        "section_4_reread_skepticism",
        "overview", "total_reread_events", "early_epoch_events", "late_epoch_events",
        "whole_file_events", "ranged_events", "code_events", "noncode_events",
        "codemap_supported_events", "total_arrival_tokens", "total_carried_tokens",
        "total_arrival_units", "total_carry_units", "total_units", "pct_of_bill",
        "carry_share_pct", "code_pct_of_bill", "noncode_pct_of_bill",
        "codemap_supported_pct_of_bill", "base64_inflation_prevented_tokens",
        "media_events", "media_tokens",
        "size_distribution_tokens", "total_units_distribution",
        "turns_carried_distribution",
        "min", "p25", "p50", "p75", "p90", "max", "mean", "token_weighted_mean",
        "by_size_bucket", "by_turn_bucket", "by_file_type", "by_result_kind",
        "concentration", "sessions_with_rereads", "sessions_for_80pct_units",
        "sessions_for_80pct_share_of_compacted", "sessions_for_80pct_share_of_rereading",
        "events_for_80pct_units", "top1_session_pct_of_reread_units",
        "top2_sessions_pct_of_reread_units", "top3_sessions_pct_of_reread_units",
        "top1_event_pct_of_reread_units", "top3_events_pct_of_reread_units",
        "ex_top1_session", "remaining_sessions_with_rereads",
        "pct_of_remaining_bill", "pct_of_full_bill",
        "combined_lever_net_units", "combined_net_pct_of_remaining_bill",
        "combined_net_pct_of_full_bill",
        "oracle_net_pct_of_remaining_bill",
        "precompact_recency", "recent_turns_n", "prior_full_read_events",
        "recent_full_read_events",
        "recent_full_read_pct_of_events",
        "recent_full_read_pct_of_units",
        "by_recency_bucket",
        "by_content_identity", "by_utilization_band", "utilization_summary",
        "edited_events", "referenced_only_events", "unused_events",
        "used_within_precompact_range_events", "used_outside_precompact_range_events",
        "mean_used_line_pct", "token_weighted_used_line_pct",
        "pct_of_reread_units", "events", "arrival_tokens", "total_units", "pct_of_bill",
        "option_pricing", "eligible_events", "hit_events", "widen_or_miss_events",
        "insist_events", "gross_saved_units", "overhead_units", "widen_penalty_units",
        "net_saved_units", "net_pct_of_bill", "net_pct_of_reread_units",
        "miss_rate_pct", "assumptions", "retry_output_tokens", "steer_deny_tokens",
        "restore_hint_tokens", "range_pad_lines", "min_steer_tokens",
        "unused_insist_widen_rate", "recent_precompact_turns_n",
    }
    | {k for k, _, _ in SIZE_BUCKETS}
    | {k for k, _, _ in TURN_BUCKETS}
    | set(RECENCY_BUCKETS)
    | set(FILE_TYPE_CLASSES)
    | set(RESULT_KINDS)
    | set(IDENTITY_CLASSES)
    | set(UTILIZATION_BANDS)
    | set(OPTION_NAMES)
)


def _pct(part: float, whole: float) -> float:
    return round((part * 100.0 / whole), 2) if whole > 0 else 0.0


def _norm_path(raw: Any) -> str:
    return raw.strip().replace("\\", "/").lower() if isinstance(raw, str) else ""


_parse_read_lines = _sizing.parse_read_lines
_normalized_body_hash = _sizing.normalized_body_hash
_extract_defs = _sizing.extract_defs
_match_edit_lines = _sizing.match_edit_lines
_merge_spans = _sizing.merge_spans
_span_line_count = _sizing.span_line_count
_spans_covered = _sizing.spans_covered
_percentiles = _sizing.percentiles


@dataclass
class PriorFileState:
    norm_path: str
    ext: str
    last_read_epoch: int
    last_read_is_full: bool
    last_body_hash: str
    full_body_hash: str
    last_line_count: int
    last_tokens: int
    last_full_read_req_seq: Optional[int] = None
    last_full_read_epoch: int = -1
    last_lines: list[tuple[int, str]] = field(default_factory=list)
    working_spans: list[tuple[int, int]] = field(default_factory=list)
    edited_since_last_read: bool = False


@dataclass
class PostCompactReReadEvent:
    session_idx: int
    epoch_full: int
    epoch_turn: int
    arrival_req_idx: int
    norm_path: str
    basename_low: str
    ext: str
    file_type: str
    result_kind: str
    is_whole_file: bool
    offset: int
    limit: int
    arrival_tokens: int
    media_tokens: int
    prevented_base64_tokens: int
    total_lines: int
    line_min: int
    line_max: int
    body_hash: str
    content_identity: str
    turns_since_precompact_full_read: Optional[int] = None
    precompact_working_spans: list[tuple[int, int]] = field(default_factory=list)
    lines: list[tuple[int, str]] = field(default_factory=list)
    defs: dict[str, tuple[int, int]] = field(default_factory=dict)
    # Post-compact follow-up usage inside the same epoch
    edited_spans: list[tuple[int, int]] = field(default_factory=list)
    followup_read_spans: list[tuple[int, int]] = field(default_factory=list)
    cited_spans: list[tuple[int, int]] = field(default_factory=list)
    symbol_spans: list[tuple[int, int]] = field(default_factory=list)
    full_rewrite: bool = False
    path_mentioned_later: bool = False
    # Billing state (filled in finalize_usage)
    prefix_tokens_at_turn: int = 0
    arrival_mult: float = MULT_WRITE_1H
    carry_mults: list[float] = field(default_factory=list)
    turns_carried: int = 0

    @property
    def is_code(self) -> bool:
        return self.file_type == "code"

    @property
    def is_codemap_supported(self) -> bool:
        return self.ext in _CODEMAP_SUFFIXES

    @property
    def is_media_file(self) -> bool:
        return self.file_type in ("image", "pdf") or self.result_kind in ("image_block", "pdf_document_block")

    @property
    def mult_sum(self) -> float:
        return self.arrival_mult + sum(self.carry_mults)

    @property
    def arrival_units(self) -> float:
        return self.arrival_tokens * self.arrival_mult

    @property
    def carry_units(self) -> float:
        return sum(self.arrival_tokens * m for m in self.carry_mults)

    @property
    def total_units(self) -> float:
        return self.arrival_units + self.carry_units

    def recency_bucket(self) -> str:
        t = self.turns_since_precompact_full_read
        if t is None:
            return "no_prior_full_read"
        if t <= 5:
            return "within_5_turns"
        if t <= 10:
            return "within_10_turns"
        if t <= 20:
            return "within_20_turns"
        return "older_full_read"

    def used_spans(self) -> list[tuple[int, int]]:
        if self.full_rewrite:
            return [(self.line_min, self.line_max)] if self.total_lines > 0 else []
        return _merge_spans(
            self.edited_spans + self.followup_read_spans + self.cited_spans + self.symbol_spans,
            min_ln=self.line_min,
            max_ln=self.line_max,
        )

    def used_line_fraction(self) -> float:
        if self.total_lines <= 0:
            return 0.0
        if self.full_rewrite:
            return 1.0
        return min(1.0, float(_span_line_count(self.used_spans())) / float(self.total_lines))

    def utilization_band(self) -> str:
        frac = self.used_line_fraction()
        if frac <= 0.0 and not self.path_mentioned_later:
            return "unused_0pct"
        if frac < 0.15:
            return "narrow_slice_lt15pct"
        if frac < 0.40:
            return "focused_region_15_40pct"
        if frac < 0.75:
            return "broad_40_75pct"
        return "whole_file_75plus"

    def estimate_range_tokens(self, spans: Sequence[tuple[int, int]]) -> int:
        if self.total_lines <= 0 or not spans:
            return 0
        ratio = min(1.0, float(_span_line_count(spans)) / float(self.total_lines))
        return max(40, int(math.ceil(self.arrival_tokens * ratio)))


class ReReadTracker:
    """Tracks pre-compact file reads/edits and post-compact re-reads + follow-up line usage."""

    def __init__(self, session_idx: int) -> None:
        self.session_idx = session_idx
        self._epoch_full: int = 0
        self._epoch_turn: int = 0
        self._cur_req_idx: int = -1
        self._req_seq: int = 0
        self._epoch_boundary_req_seq: dict[int, int] = {}
        self._prior_files: dict[str, PriorFileState] = {}
        self._epoch_host_file_hashes: dict[tuple[int, str], str] = {}
        self.events: list[PostCompactReReadEvent] = []
        self._active_by_path: dict[str, list[PostCompactReReadEvent]] = {}

    def on_boundary(self, btype: str, epoch_full: int) -> None:
        if btype == "full_compaction":
            self._epoch_full = epoch_full
            self._epoch_turn = 0
            self._epoch_boundary_req_seq[epoch_full] = self._req_seq
            self._active_by_path.clear()

    def on_request(self, req_idx: int, epoch_full: int) -> None:
        self._cur_req_idx = req_idx
        self._req_seq += 1
        self._epoch_full = epoch_full
        if epoch_full > 0:
            self._epoch_turn += 1

    def on_host_restored_file(self, epoch_full: int, norm_path: str, text: str) -> None:
        if not norm_path:
            return
        lines = _parse_read_lines(text, 0)
        bhash = _normalized_body_hash(lines)
        if bhash:
            self._epoch_host_file_hashes[(epoch_full, norm_path)] = bhash

    def on_tool_start(self, name: str, args: Mapping[str, Any]) -> None:
        if not isinstance(args, Mapping):
            return
        np = _norm_path(args.get("file_path") or args.get("path"))
        if not np:
            return
        if name in ("Edit", "MultiEdit", "Write", "NotebookEdit"):
            pf = self._prior_files.get(np)
            if pf is not None:
                pf.edited_since_last_read = True
                if name == "Edit" and pf.last_lines:
                    pf.working_spans = _merge_spans(
                        pf.working_spans + _match_edit_lines(pf.last_lines, str(args.get("old_string") or ""))
                    )
                elif name == "MultiEdit" and pf.last_lines:
                    for ed in (args.get("edits") if isinstance(args.get("edits"), list) else ()):
                        if isinstance(ed, Mapping):
                            pf.working_spans = _merge_spans(
                                pf.working_spans + _match_edit_lines(pf.last_lines, str(ed.get("old_string") or ""))
                            )
            for ev in self._active_by_path.get(np, ()):
                if ev.epoch_full != self._epoch_full:
                    continue
                if name == "Write":
                    ev.full_rewrite = True
                elif name == "Edit":
                    spans = _match_edit_lines(ev.lines, str(args.get("old_string") or ""))
                    if spans:
                        ev.edited_spans.extend(spans)
                    else:
                        ev.path_mentioned_later = True
                elif name == "MultiEdit":
                    for ed in (args.get("edits") if isinstance(args.get("edits"), list) else ()):
                        if isinstance(ed, Mapping):
                            ev.edited_spans.extend(_match_edit_lines(ev.lines, str(ed.get("old_string") or "")))
                else:
                    ev.path_mentioned_later = True
        elif name == "Read" and self._epoch_full > 0:
            off = int(args.get("offset") or 0) if str(args.get("offset") or "").isdigit() else 0
            lim = int(args.get("limit") or 0) if str(args.get("limit") or "").isdigit() else 0
            if off > 0 or lim > 0:
                start = max(1, off)
                end = start + max(1, lim) - 1 if lim > 0 else start + 200
                for ev in self._active_by_path.get(np, ()):
                    if ev.epoch_full == self._epoch_full:
                        ev.followup_read_spans.append((start, end))

    def _record_file_read(
        self,
        *,
        norm_path: str,
        offset: int,
        limit: int,
        is_full: bool,
        sized: _sizing.SizedReadResult,
    ) -> None:
        if not norm_path:
            return
        ext = Path(norm_path).suffix.lower()
        lines = _parse_read_lines(sized.clean_text, offset)
        bhash = _normalized_body_hash(lines, sized.media_hash)
        tok = sized.total_tokens
        line_min = lines[0][0] if lines else (offset if offset > 0 else 1)
        line_max = lines[-1][0] if lines else max(line_min, line_min + max(0, limit - 1))

        prior = self._prior_files.get(norm_path)
        if self._epoch_full > 0 and prior is not None and prior.last_read_epoch < self._epoch_full and tok > 0:
            host_hash = self._epoch_host_file_hashes.get((self._epoch_full, norm_path), "")
            cmp_full_hash = prior.full_body_hash or prior.last_body_hash
            if host_hash and bhash and host_hash == bhash:
                identity = "host_already_restored_identical"
            elif not bhash or not cmp_full_hash:
                identity = "unverifiable"
            elif is_full and prior.full_body_hash and bhash == prior.full_body_hash:
                identity = "byte_identical_whole"
            elif bhash == prior.last_body_hash and prior.last_read_is_full:
                identity = "byte_identical_whole"
            elif bhash == prior.last_body_hash:
                identity = "byte_identical_partial_overlap"
            elif not is_full and prior.last_read_is_full and prior.last_lines and lines:
                prior_map = dict(prior.last_lines)
                matches = sum(1 for lno, txt in lines if prior_map.get(lno) == txt)
                if matches >= max(1, int(len(lines) * 0.95)):
                    identity = "byte_identical_partial_overlap"
                elif prior.edited_since_last_read:
                    identity = "changed_after_session_edit"
                else:
                    identity = "changed_externally"
            elif prior.edited_since_last_read:
                identity = "changed_after_session_edit"
            else:
                identity = "changed_externally"

            turns_before_compact: Optional[int] = None
            if prior.last_full_read_req_seq is not None and prior.last_full_read_epoch < self._epoch_full:
                b_seq = self._epoch_boundary_req_seq.get(self._epoch_full, self._req_seq)
                turns_before_compact = max(0, b_seq - prior.last_full_read_req_seq)

            ev = PostCompactReReadEvent(
                session_idx=self.session_idx,
                epoch_full=self._epoch_full,
                epoch_turn=self._epoch_turn,
                arrival_req_idx=self._cur_req_idx + 1,
                norm_path=norm_path,
                basename_low=norm_path.rsplit("/", 1)[-1],
                ext=ext,
                file_type=sized.file_type,
                result_kind=sized.result_kind,
                is_whole_file=is_full,
                offset=offset,
                limit=limit,
                arrival_tokens=tok,
                media_tokens=sized.media_tokens,
                prevented_base64_tokens=sized.prevented_base64_tokens,
                total_lines=len(lines),
                line_min=line_min,
                line_max=line_max,
                body_hash=bhash,
                content_identity=identity,
                turns_since_precompact_full_read=turns_before_compact,
                precompact_working_spans=_merge_spans(prior.working_spans),
                lines=lines,
                defs=_extract_defs(lines),
            )
            self.events.append(ev)
            self._active_by_path.setdefault(norm_path, []).append(ev)

        new_spans = list(prior.working_spans) if prior is not None else []
        if not is_full and lines:
            new_spans = _merge_spans(new_spans + [(line_min, line_max)])
        if prior is None or self._epoch_full >= prior.last_read_epoch:
            same_ep = (prior is not None and prior.last_read_epoch == self._epoch_full)
            keep_full_hash = bhash if is_full else (prior.full_body_hash if same_ep else "")
            keep_edited = False if is_full else (prior.edited_since_last_read if same_ep else False)
            full_seq = self._req_seq if is_full else (prior.last_full_read_req_seq if prior is not None else None)
            full_ep = self._epoch_full if is_full else (prior.last_full_read_epoch if prior is not None else -1)
            self._prior_files[norm_path] = PriorFileState(
                norm_path=norm_path,
                ext=ext,
                last_read_epoch=self._epoch_full,
                last_read_is_full=is_full or (prior.last_read_is_full if same_ep else False),
                last_body_hash=bhash or (prior.last_body_hash if prior else ""),
                full_body_hash=keep_full_hash,
                last_line_count=len(lines) or (prior.last_line_count if prior else 0),
                last_tokens=tok or (prior.last_tokens if prior else 0),
                last_full_read_req_seq=full_seq,
                last_full_read_epoch=full_ep,
                last_lines=lines if is_full or not (prior and prior.last_lines) else prior.last_lines,
                working_spans=new_spans,
                edited_since_last_read=keep_edited,
            )

    def on_read_result(self, args: Mapping[str, Any], result: Any) -> _sizing.SizedReadResult:
        if not isinstance(args, Mapping):
            return _sizing.size_read_result(result)
        np = _norm_path(args.get("file_path") or args.get("path"))
        ext = Path(np).suffix.lower() if np else ""
        sized = _sizing.size_read_result(result, ext=ext, args=args, is_bash_cat=False)
        if not np:
            return sized
        try:
            off = int(args.get("offset") or 0)
        except (TypeError, ValueError):
            off = 0
        try:
            lim = int(args.get("limit") or 0)
        except (TypeError, ValueError):
            lim = 0
        self._record_file_read(norm_path=np, offset=off, limit=lim, is_full=(off <= 0 and lim <= 0), sized=sized)
        return sized

    def on_bash_read_result(self, file_read_info: Any, result: Any) -> Optional[_sizing.SizedReadResult]:
        fk = _norm_path(getattr(file_read_info, "file_key", ""))
        if not fk:
            return None
        ext = Path(fk).suffix.lower()
        body_text = getattr(file_read_info, "body_text", None)
        payload = body_text if isinstance(body_text, str) and body_text else result
        sized = _sizing.size_read_result(payload, ext=ext, is_bash_cat=True)
        lr = getattr(file_read_info, "line_range", None)
        is_full = bool(getattr(file_read_info, "is_full_file", False))
        off = int(lr[0]) if (not is_full and isinstance(lr, (list, tuple)) and len(lr) == 2) else 0
        lim = int(lr[1] - lr[0] + 1) if (not is_full and isinstance(lr, (list, tuple)) and len(lr) == 2 and lr[1] >= lr[0]) else 0
        self._record_file_read(norm_path=fk, offset=off, limit=lim, is_full=is_full, sized=sized)
        return sized

    def finalize_usage(
        self,
        usage_snaps: Sequence[_att_parts.DeepRequestSnapshot],
        turn_traces: Mapping[int, Any],
    ) -> None:
        if not usage_snaps or not self.events:
            return
        req_pos = {s.req_index: idx for idx, s in enumerate(usage_snaps)}

        def _first_pos(req_idx: int) -> Optional[int]:
            if req_idx in req_pos:
                return req_pos[req_idx]
            for idx, s in enumerate(usage_snaps):
                if s.req_index >= req_idx:
                    return idx
            return None

        for ev in self.events:
            arr_pos = _first_pos(ev.arrival_req_idx)
            if arr_pos is None:
                continue
            arr_snap = usage_snaps[arr_pos]
            ev.prefix_tokens_at_turn = int(getattr(arr_snap, "prompt_tokens", 0) or 0)
            ev.arrival_mult = _att_parts.req_arrival_mult(arr_snap)
            later = [
                i for i in range(arr_pos + 1, len(usage_snaps))
                if usage_snaps[i].epoch_full == arr_snap.epoch_full
            ]
            ev.turns_carried = len(later)
            ev.carry_mults = [_att_parts.req_carry_mult(usage_snaps[i]) for i in later]

            path_hash = _hunt.sha16("path:" + ev.norm_path)
            for pos in [arr_pos] + later:
                tr = turn_traces.get(usage_snaps[pos].req_index)
                if not tr:
                    continue
                if path_hash in getattr(tr, "file_path_hashes", ()):
                    ev.path_mentioned_later = True
                txt = getattr(tr, "searchable_text", "") or ""
                if not txt:
                    continue
                if ev.basename_low and len(ev.basename_low) >= 4 and ev.basename_low in txt.lower():
                    ev.path_mentioned_later = True
                    low_txt = txt.lower()
                    pos_idx = 0
                    while True:
                        found = low_txt.find(ev.basename_low, pos_idx)
                        if found < 0:
                            break
                        window = txt[found:found + len(ev.basename_low) + 40]
                        for m in _LINE_REF_RE.finditer(window):
                            a = int(m.group(1))
                            b = int(m.group(2)) if m.group(2) else a
                            if ev.line_min <= a <= ev.line_max:
                                ev.cited_spans.append((a, min(ev.line_max, max(a, b))))
                        pos_idx = found + len(ev.basename_low)
                for sym, span in ev.defs.items():
                    if len(sym) >= 6 and sym in txt:
                        ev.symbol_spans.append(span)


def _extra_turn_cost(prefix_tokens: int) -> float:
    return float(max(0, prefix_tokens)) * MULT_READ + float(RETRY_OUTPUT_TOKENS) * MULT_OUTPUT


@dataclass(frozen=True)
class _EventOptionScore:
    hit: int = 0
    miss: int = 0
    insist: int = 0
    gross: float = 0.0
    ovh: float = 0.0
    pen: float = 0.0
    net: float = 0.0


def _accum(opt: dict[str, Any], sc: _EventOptionScore) -> None:
    opt["eligible_events"] += 1
    opt["hit_events"] += sc.hit
    opt["widen_or_miss_events"] += sc.miss
    opt["insist_events"] += sc.insist
    opt["gross_saved_units"] += sc.gross
    opt["overhead_units"] += sc.ovh
    opt["widen_penalty_units"] += sc.pen
    opt["net_saved_units"] += sc.net


def _score_outline_option(
    ev: PostCompactReReadEvent, T: int, M: float, ext_turn: float,
    band: str, used_frac: float, used_sp: list[tuple[int, int]], out_tok: int,
) -> _EventOptionScore:
    outline_ovh = ext_turn + out_tok * M
    if band == "unused_0pct":
        # Never 100% avoidable: replace with outline (out_tok) and price insist/widen risk!
        p = UNUSED_INSIST_WIDEN_RATE
        gross = (1.0 - p) * max(0, T - out_tok) * M
        ovh = (1.0 - p) * ext_turn
        pen = p * outline_ovh
        net = gross - ovh - pen
        return _EventOptionScore(hit=(1 if net > 0 else 0), miss=(0 if net > 0 else 1), insist=(0 if net > 0 else 1), gross=gross, ovh=ovh, pen=pen, net=net)
    if (not ev.edited_spans) and used_frac < 0.15:
        gross = max(0, T - out_tok) * M
        net = gross - ext_turn
        if net > 0:
            return _EventOptionScore(hit=1, gross=gross, ovh=ext_turn, net=net)
        return _EventOptionScore(miss=1, pen=outline_ovh, net=-outline_ovh)
    if used_frac < 0.40:
        R = ev.estimate_range_tokens(_merge_spans(used_sp, pad=25, min_ln=ev.line_min, max_ln=ev.line_max))
        gross = max(0, T - out_tok - R) * M
        net = gross - ext_turn
        if net > 0:
            return _EventOptionScore(hit=1, gross=gross, ovh=ext_turn, net=net)
        return _EventOptionScore(miss=1, pen=outline_ovh, net=-outline_ovh)
    return _EventOptionScore(miss=1, insist=1, pen=outline_ovh, net=-outline_ovh)


def _eval_event_options(ev: PostCompactReReadEvent) -> tuple[Optional[_EventOptionScore], dict[str, Optional[_EventOptionScore]]]:
    """Evaluate oracle_perfect_range and each explicit individual lever for one whole-file event."""
    T, M, ext_turn = ev.arrival_tokens, ev.mult_sum, _extra_turn_cost(ev.prefix_tokens_at_turn)
    used_sp, used_frac, band = ev.used_spans(), ev.used_line_fraction(), ev.utilization_band()
    unchanged = ev.content_identity in ("host_already_restored_identical", "byte_identical_whole")
    line_addr = (not ev.is_media_file) and ev.total_lines > 0
    padded_work = _merge_spans(ev.precompact_working_spans, pad=RANGE_PAD_LINES, min_ln=ev.line_min, max_ln=ev.line_max) if line_addr else []
    work_tok = ev.estimate_range_tokens(padded_work) if padded_work else 0
    work_fits = line_addr and bool(padded_work) and 0 < work_tok <= int(T * 0.60)
    out_tok = min(MAX_OUTLINE_TOKENS, max(120, int(T * OUTLINE_RATIO)))
    outline_fits = unchanged and line_addr and ev.is_code and T >= MIN_OUTLINE_TOKENS and out_tok <= int(T * 0.33)
    cm_tok = min(800, max(100, int(T * 0.18)))
    cm_fits = unchanged and line_addr and ev.is_codemap_supported and T >= MIN_OUTLINE_TOKENS and cm_tok <= int(T * 0.33)

    indiv: dict[str, Optional[_EventOptionScore]] = {k: None for k in INDIVIDUAL_LEVERS}

    # 1. host_restored_skip (exact byte-identical copy already in host post-compact context)
    if ev.content_identity == "host_already_restored_identical" and T >= 1000:
        ovh = ext_turn + HOST_SKIP_DENY_TOKENS * M
        indiv["host_restored_skip"] = _EventOptionScore(hit=1, gross=T * M, ovh=ovh, net=T * M - ovh)

    # 2. restore_guided_ranged_read (Layer 1: 0 extra turn on hit; widen penalty on miss/unused)
    if unchanged and work_fits:
        hint_ovh = RESTORE_HINT_TOKENS * M
        if band == "unused_0pct":
            p = UNUSED_INSIST_WIDEN_RATE
            gross = (1.0 - p) * (T - work_tok) * M
            ovh = (1.0 - p) * hint_ovh
            pen = p * (ext_turn + work_tok * M + hint_ovh)
            net = gross - ovh - pen
            indiv["restore_guided_ranged_read"] = _EventOptionScore(
                hit=(1 if net > 0 else 0), miss=(0 if net > 0 else 1), gross=gross, ovh=ovh, pen=pen, net=net,
            )
        elif _spans_covered(used_sp, padded_work):
            gross = (T - work_tok) * M
            indiv["restore_guided_ranged_read"] = _EventOptionScore(hit=1, gross=gross, ovh=hint_ovh, net=gross - hint_ovh)
        else:
            pen = ext_turn + work_tok * M + hint_ovh
            indiv["restore_guided_ranged_read"] = _EventOptionScore(miss=1, ovh=hint_ovh, pen=pen, net=-pen)

    # 3. pretool_ranged_steer (Layer 2: PreToolUse soft steer to pre-compact working range)
    if unchanged and work_fits and T >= MIN_STEER_TOKENS:
        steer_ovh = ext_turn + STEER_DENY_TOKENS * M
        if band == "unused_0pct":
            p = UNUSED_INSIST_WIDEN_RATE
            gross = (1.0 - p) * (T - work_tok) * M
            ovh = (1.0 - p) * steer_ovh
            pen = p * (steer_ovh + ext_turn + work_tok * M)
            net = gross - ovh - pen
            indiv["pretool_ranged_steer"] = _EventOptionScore(
                hit=(1 if net > 0 else 0), miss=(0 if net > 0 else 1), insist=(0 if net > 0 else 1),
                gross=gross, ovh=ovh, pen=pen, net=net,
            )
        elif _spans_covered(used_sp, padded_work):
            gross = (T - work_tok) * M
            indiv["pretool_ranged_steer"] = _EventOptionScore(hit=1, gross=gross, ovh=steer_ovh, net=gross - steer_ovh)
        elif band in ("broad_40_75pct", "whole_file_75plus"):
            indiv["pretool_ranged_steer"] = _EventOptionScore(miss=1, insist=1, pen=steer_ovh, net=-steer_ovh)
        else:
            pen = steer_ovh + ext_turn + work_tok * M
            indiv["pretool_ranged_steer"] = _EventOptionScore(miss=1, pen=pen, net=-pen)

    # 4. pretool_outline_substitute (outline for code files)
    if outline_fits:
        indiv["pretool_outline_substitute"] = _score_outline_option(ev, T, M, ext_turn, band, used_frac, used_sp, out_tok)

    # 5. codemap_lookup (Python / JS / TS)
    if cm_fits:
        indiv["codemap_lookup"] = _score_outline_option(ev, T, M, ext_turn, band, used_frac, used_sp, cm_tok)

    # 0. oracle_perfect_range (never prices unused_0pct as 100% avoidable!)
    oracle_sc: Optional[_EventOptionScore] = None
    if band != "whole_file_75plus":
        if ev.content_identity == "host_already_restored_identical":
            oracle_sc = _EventOptionScore(hit=1, gross=T * M, net=T * M)
        elif band == "unused_0pct":
            repls: list[int] = []
            if unchanged and work_fits:
                repls.append(work_tok)
            if outline_fits:
                repls.append(out_tok)
            if cm_fits:
                repls.append(cm_tok)
            if repls:
                best_repl = min(repls)
                p = UNUSED_INSIST_WIDEN_RATE
                gross = (1.0 - p) * max(0, T - best_repl) * M
                pen = p * (ext_turn + best_repl * M)
                net = gross - pen
                oracle_sc = _EventOptionScore(
                    hit=(1 if net > 0 else 0), miss=(0 if net > 0 else 1), gross=gross, pen=pen, net=net,
                )
        elif line_addr:
            R = ev.estimate_range_tokens(_merge_spans(used_sp, pad=20, min_ln=ev.line_min, max_ln=ev.line_max))
            if R < T:
                oracle_sc = _EventOptionScore(hit=1, gross=(T - R) * M, net=(T - R) * M)

    return oracle_sc, indiv


def _price_options(events: Sequence[PostCompactReReadEvent], main_bill: float, total_reread_u: float) -> dict[str, dict[str, Any]]:
    acc: dict[str, dict[str, Any]] = {
        opt: {
            "eligible_events": 0, "hit_events": 0, "widen_or_miss_events": 0, "insist_events": 0,
            "gross_saved_units": 0.0, "overhead_units": 0.0, "widen_penalty_units": 0.0,
            "net_saved_units": 0.0, "net_pct_of_bill": 0.0, "net_pct_of_reread_units": 0.0, "miss_rate_pct": 0.0,
        }
        for opt in OPTION_NAMES
    }

    for ev in events:
        if not ev.is_whole_file:
            continue
        oracle_sc, indiv = _eval_event_options(ev)
        if oracle_sc is not None:
            _accum(acc["oracle_perfect_range"], oracle_sc)
        for name in INDIVIDUAL_LEVERS:
            sc = indiv[name]
            if sc is not None:
                _accum(acc[name], sc)
        # Combined zero-loss lever dispatches strictly over the explicit individual levers
        # in priority order: guaranteed subset of the union of its parts!
        for name in INDIVIDUAL_LEVERS:
            sc = indiv[name]
            if sc is not None:
                _accum(acc["combined_zero_loss_lever"], sc)
                break

    for o in acc.values():
        for k in ("gross_saved_units", "overhead_units", "widen_penalty_units", "net_saved_units"):
            o[k] = round(o[k], 2)
        o["net_pct_of_bill"] = _pct(o["net_saved_units"], main_bill)
        o["net_pct_of_reread_units"] = _pct(o["net_saved_units"], total_reread_u)
        o["miss_rate_pct"] = _pct(o["widen_or_miss_events"], o["eligible_events"])
    return acc


def build_skepticism_report(
    events: Sequence[PostCompactReReadEvent],
    *,
    main_bill: float,
    compacted_sessions: int,
    session_bills: Optional[Mapping[int, float]] = None,
) -> dict[str, Any]:
    """Aggregate all post-compaction file re-read skepticism metrics (aggregates only)."""
    total_arr_tok = sum(e.arrival_tokens for e in events)
    total_carry_tok = sum(e.arrival_tokens * e.turns_carried for e in events)
    total_arr_u = sum(e.arrival_units for e in events)
    total_carry_u = sum(e.carry_units for e in events)
    total_u = total_arr_u + total_carry_u
    code_u = sum(e.total_units for e in events if e.is_code)
    noncode_u = sum(e.total_units for e in events if not e.is_code)
    cm_u = sum(e.total_units for e in events if e.is_codemap_supported)
    prevented_b64_tok = sum(e.prevented_base64_tokens for e in events)
    media_events = sum(1 for e in events if e.media_tokens > 0 or e.is_media_file)
    media_tok = sum(e.media_tokens for e in events)

    def _mk_buckets(keys: Sequence[str]) -> dict[str, dict[str, Any]]:
        return {k: {"events": 0, "arrival_tokens": 0, "total_units": 0.0, "pct_of_reread_units": 0.0, "pct_of_bill": 0.0} for k in keys}

    size_b = _mk_buckets([k for k, _, _ in SIZE_BUCKETS])
    turn_b = _mk_buckets([k for k, _, _ in TURN_BUCKETS])
    ft_b = _mk_buckets(FILE_TYPE_CLASSES)
    rk_b = _mk_buckets(RESULT_KINDS)
    rec_b = _mk_buckets(RECENCY_BUCKETS)
    id_b = _mk_buckets(IDENTITY_CLASSES)
    util_b = _mk_buckets(UTILIZATION_BANDS)

    by_sess_units: dict[int, float] = {}
    edited_ev = ref_only_ev = unused_ev = in_range_ev = out_range_ev = 0
    weighted_used_num = 0.0
    used_fracs: list[float] = []
    prior_full_ev = recent_full_ev = 0
    recent_full_u = 0.0

    for e in events:
        eu = e.total_units
        by_sess_units[e.session_idx] = by_sess_units.get(e.session_idx, 0.0) + eu
        for k, lo, hi in SIZE_BUCKETS:
            if e.arrival_tokens >= lo and (hi is None or e.arrival_tokens < hi):
                size_b[k]["events"] += 1; size_b[k]["arrival_tokens"] += e.arrival_tokens; size_b[k]["total_units"] += eu
                break
        for k, lo, hi in TURN_BUCKETS:
            if e.turns_carried >= lo and (hi is None or e.turns_carried < hi):
                turn_b[k]["events"] += 1; turn_b[k]["arrival_tokens"] += e.arrival_tokens; turn_b[k]["total_units"] += eu
                break
        ft_key = e.file_type if e.file_type in ft_b else "other"
        ft_b[ft_key]["events"] += 1; ft_b[ft_key]["arrival_tokens"] += e.arrival_tokens; ft_b[ft_key]["total_units"] += eu
        rk_key = e.result_kind if e.result_kind in rk_b else "text"
        rk_b[rk_key]["events"] += 1; rk_b[rk_key]["arrival_tokens"] += e.arrival_tokens; rk_b[rk_key]["total_units"] += eu
        rb = rec_b[e.recency_bucket()]
        rb["events"] += 1; rb["arrival_tokens"] += e.arrival_tokens; rb["total_units"] += eu
        if e.turns_since_precompact_full_read is not None:
            prior_full_ev += 1
            if e.turns_since_precompact_full_read <= RECENT_PRECOMPACT_TURNS_N:
                recent_full_ev += 1
                recent_full_u += eu
        ib = id_b[e.content_identity if e.content_identity in id_b else "unverifiable"]
        ib["events"] += 1; ib["arrival_tokens"] += e.arrival_tokens; ib["total_units"] += eu
        band = e.utilization_band()
        ub = util_b[band]
        ub["events"] += 1; ub["arrival_tokens"] += e.arrival_tokens; ub["total_units"] += eu
        uf = e.used_line_fraction()
        used_fracs.append(uf * 100.0)
        weighted_used_num += uf * 100.0 * e.arrival_tokens
        if e.edited_spans or e.full_rewrite:
            edited_ev += 1
        elif band != "unused_0pct":
            ref_only_ev += 1
        else:
            unused_ev += 1
        if e.precompact_working_spans and band != "unused_0pct":
            padded = _merge_spans(e.precompact_working_spans, pad=RANGE_PAD_LINES, min_ln=e.line_min, max_ln=e.line_max)
            if _spans_covered(e.used_spans(), padded):
                in_range_ev += 1
            else:
                out_range_ev += 1

    for group in (size_b, turn_b, ft_b, rk_b, rec_b, id_b, util_b):
        for b in group.values():
            b["total_units"] = round(b["total_units"], 2)
            b["pct_of_reread_units"] = _pct(b["total_units"], total_u)
            b["pct_of_bill"] = _pct(b["total_units"], main_bill)

    sess_ranked = sorted(by_sess_units.items(), key=lambda kv: (-kv[1], kv[0]))
    sess_sorted = [u for _, u in sess_ranked]
    ev_sorted = sorted((e.total_units for e in events), reverse=True)

    def _count_for_80pct(vals: Sequence[float]) -> int:
        if not vals or total_u <= 0:
            return 0
        running, target = 0.0, total_u * 0.80
        for idx, v in enumerate(vals, start=1):
            running += v
            if running >= target:
                return idx
        return len(vals)

    # Ex-top-1 session (leave-one-out concentration stress test)
    top1_sess_idx = sess_ranked[0][0] if sess_ranked else None
    ex_events = [e for e in events if top1_sess_idx is not None and e.session_idx != top1_sess_idx]
    top1_bill = float((session_bills or {}).get(top1_sess_idx, 0.0)) if top1_sess_idx is not None else 0.0
    rem_bill = max(0.0, main_bill - top1_bill)
    ex_arr_tok = sum(e.arrival_tokens for e in ex_events)
    ex_total_u = sum(e.total_units for e in ex_events)
    ex_opts = _price_options(ex_events, rem_bill, ex_total_u)

    sess_80, ev_80 = _count_for_80pct(sess_sorted), _count_for_80pct(ev_sorted)
    turns_dist = _percentiles([e.turns_carried for e in events])
    turns_dist["token_weighted_mean"] = (
        round(sum(e.turns_carried * e.arrival_tokens for e in events) / float(total_arr_tok), 2) if total_arr_tok > 0 else 0.0
    )

    return {
        "overview": {
            "total_reread_events": len(events), "early_epoch_events": sum(1 for e in events if e.epoch_turn <= 5),
            "late_epoch_events": sum(1 for e in events if e.epoch_turn > 5), "whole_file_events": sum(1 for e in events if e.is_whole_file),
            "ranged_events": sum(1 for e in events if not e.is_whole_file), "code_events": sum(1 for e in events if e.is_code),
            "noncode_events": sum(1 for e in events if not e.is_code), "codemap_supported_events": sum(1 for e in events if e.is_codemap_supported),
            "media_events": media_events, "media_tokens": media_tok,
            "base64_inflation_prevented_tokens": prevented_b64_tok,
            "total_arrival_tokens": total_arr_tok, "total_carried_tokens": total_carry_tok,
            "total_arrival_units": round(total_arr_u, 2), "total_carry_units": round(total_carry_u, 2),
            "total_units": round(total_u, 2), "pct_of_bill": _pct(total_u, main_bill),
            "carry_share_pct": _pct(total_carry_u, total_u), "code_pct_of_bill": _pct(code_u, main_bill),
            "noncode_pct_of_bill": _pct(noncode_u, main_bill), "codemap_supported_pct_of_bill": _pct(cm_u, main_bill),
        },
        "size_distribution_tokens": _percentiles([e.arrival_tokens for e in events]),
        "total_units_distribution": _percentiles([e.total_units for e in events]),
        "turns_carried_distribution": turns_dist,
        "by_size_bucket": size_b,
        "by_turn_bucket": turn_b,
        "by_file_type": ft_b,
        "by_result_kind": rk_b,
        "concentration": {
            "sessions_with_rereads": len(sess_sorted), "sessions_for_80pct_units": sess_80,
            "sessions_for_80pct_share_of_compacted": _pct(sess_80, compacted_sessions),
            "sessions_for_80pct_share_of_rereading": _pct(sess_80, len(sess_sorted)),
            "events_for_80pct_units": ev_80, "top1_session_pct_of_reread_units": _pct(sum(sess_sorted[:1]), total_u),
            "top2_sessions_pct_of_reread_units": _pct(sum(sess_sorted[:2]), total_u),
            "top3_sessions_pct_of_reread_units": _pct(sum(sess_sorted[:3]), total_u),
            "top1_event_pct_of_reread_units": _pct(sum(ev_sorted[:1]), total_u),
            "top3_events_pct_of_reread_units": _pct(sum(ev_sorted[:3]), total_u),
            "ex_top1_session": {
                "remaining_sessions_with_rereads": max(0, len(sess_sorted) - 1),
                "events": len(ex_events),
                "arrival_tokens": ex_arr_tok,
                "total_units": round(ex_total_u, 2),
                "pct_of_remaining_bill": _pct(ex_total_u, rem_bill),
                "pct_of_full_bill": _pct(ex_total_u, main_bill),
                "combined_lever_net_units": ex_opts["combined_zero_loss_lever"]["net_saved_units"],
                "combined_net_pct_of_remaining_bill": ex_opts["combined_zero_loss_lever"]["net_pct_of_bill"],
                "combined_net_pct_of_full_bill": _pct(ex_opts["combined_zero_loss_lever"]["net_saved_units"], main_bill),
                "oracle_net_pct_of_remaining_bill": ex_opts["oracle_perfect_range"]["net_pct_of_bill"],
            },
        },
        "precompact_recency": {
            "recent_turns_n": RECENT_PRECOMPACT_TURNS_N,
            "prior_full_read_events": prior_full_ev,
            "recent_full_read_events": recent_full_ev,
            "recent_full_read_pct_of_events": _pct(recent_full_ev, len(events)),
            "recent_full_read_pct_of_units": _pct(recent_full_u, total_u),
            "by_recency_bucket": rec_b,
        },
        "by_content_identity": id_b,
        "by_utilization_band": util_b,
        "utilization_summary": {
            "edited_events": edited_ev, "referenced_only_events": ref_only_ev, "unused_events": unused_ev,
            "used_within_precompact_range_events": in_range_ev, "used_outside_precompact_range_events": out_range_ev,
            "mean_used_line_pct": round(sum(used_fracs) / float(len(used_fracs)), 2) if used_fracs else 0.0,
            "token_weighted_used_line_pct": round(weighted_used_num / float(total_arr_tok), 2) if total_arr_tok > 0 else 0.0,
        },
        "option_pricing": _price_options(events, main_bill, total_u),
        "assumptions": {
            "retry_output_tokens": RETRY_OUTPUT_TOKENS, "steer_deny_tokens": STEER_DENY_TOKENS,
            "restore_hint_tokens": RESTORE_HINT_TOKENS, "range_pad_lines": RANGE_PAD_LINES,
            "min_steer_tokens": MIN_STEER_TOKENS, "unused_insist_widen_rate": UNUSED_INSIST_WIDEN_RATE,
            "recent_precompact_turns_n": RECENT_PRECOMPACT_TURNS_N,
        },
    }


def format_skepticism_section(s4: Mapping[str, Any]) -> list[str]:
    return _sizing.format_skepticism_section(
        s4,
        identity_classes=IDENTITY_CLASSES,
        utilization_bands=UTILIZATION_BANDS,
        option_names=OPTION_NAMES,
    )
