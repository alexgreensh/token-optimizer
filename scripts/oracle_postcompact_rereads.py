#!/usr/bin/env python3
"""Skeptical dissection of post-compaction file re-reads & honest option pricing.

Extends `scripts/oracle_postcompact_restore.py` with aggregates-only metrics to
stress-test the headline "9.5% of bill" post-compact file re-read finding:
  1. Per-event size distribution (min/p25/p50/p75/p90/max/mean + token buckets)
     and session/event concentration (Pareto: sessions & events carrying 80% of
     the bill, top-1/2/3 session & event share, code vs non-code vs codemap).
  2. Content byte-identity vs pre-compaction reads (line-gutter normalized hash,
     in-session edit detection, host-restored overlap).
  3. Actual post-compaction file utilization (exact Edit `old_string` line
     spans, follow-up ranged Reads, line citations, symbol definitions -> used
     line fraction, utilization bands, pre-compact working-range overlap).
  4. Turns carried after the re-read (distribution, turn buckets, arrival vs
     carry billing split).
  5. Honest pricing of 6 candidate interventions (oracle perfect range,
     host-restored skip, restore-guided ranged read, PreToolUse ranged steer,
     PreToolUse outline substitute, TO codemap lookup, and combined zero-loss
     lever), explicitly charging extra-turn cache-read/output cost AND full
     widen/insist penalties whenever a narrow read misses needed lines.

Strictly aggregates-only; closed-set output strings; Python 3.9 stdlib only.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import math
from pathlib import Path
import re
import sys
from typing import Any, Mapping, Optional, Sequence

_SCRIPTS_DIR = Path(__file__).resolve().parent

try:
    from scripts import bench_replay as _replay
    from scripts import oracle_attachments_other_parts as _att_parts
    from scripts import oracle_savings_hunt_parts as _hunt
except ImportError:
    if str(_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(_SCRIPTS_DIR))
    import bench_replay as _replay
    import oracle_attachments_other_parts as _att_parts
    import oracle_savings_hunt_parts as _hunt

MULT_READ = _att_parts.MULT_READ
MULT_WRITE_1H = _att_parts.MULT_WRITE_1H
MULT_OUTPUT = _att_parts.MULT_OUTPUT

# Honest intervention pricing parameters (explicit, inspectable, conservative).
RETRY_OUTPUT_TOKENS = 80       # Assistant output tokens for retry / widen call
STEER_DENY_TOKENS = 140        # PreToolUse deny + working-range guidance
HOST_SKIP_DENY_TOKENS = 80     # PreToolUse deny pointing to host-restored file
RESTORE_HINT_TOKENS = 22       # Per-file working-range bullet in compact_restore
RANGE_PAD_LINES = 40           # Context padding around pre-compact working range
MIN_STEER_TOKENS = 2500        # Break-even size floor for PreToolUse steering
MIN_OUTLINE_TOKENS = 1500      # Floor for outline / codemap substitution
MAX_OUTLINE_TOKENS = 900       # Cap on outline tokens
OUTLINE_RATIO = 0.22           # Typical code outline ratio (bounded <= 0.33)
NONCODE_STEER_FLOOR = 6000     # Higher floor for non-code files without outline

_CODEMAP_SUFFIXES = frozenset({
    ".py", ".pyi", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".mts", ".cts",
})
_CODE_SUFFIXES = _CODEMAP_SUFFIXES | frozenset({
    ".go", ".rs", ".java", ".kt", ".kts", ".swift", ".c", ".cc", ".cpp", ".cxx",
    ".h", ".hh", ".hpp", ".cs", ".rb", ".php", ".sh", ".bash", ".zsh", ".sql",
    ".html", ".css", ".scss", ".vue", ".svelte", ".scala", ".lua", ".zig",
})

_READ_GUTTER_RE = re.compile(r"^\s*(\d+)(?:\u2192|\t)(.*)$")
_DEF_PATTERNS = (
    re.compile(r"^\s*(?:async\s+)?(?:def|class)\s+([A-Za-z_][A-Za-z0-9_]{3,})"),
    re.compile(r"^\s*(?:export\s+)?(?:async\s+)?(?:function|class|interface|type|const|let)\s+([A-Za-z_][A-Za-z0-9_]{3,})"),
    re.compile(r"^\s*(?:pub\s+)?(?:fn|struct|enum|trait|impl|func)\s+(?:\([^)]*\)\s*)?([A-Za-z_][A-Za-z0-9_]{3,})"),
)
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

OPTION_NAMES: tuple[str, ...] = (
    "oracle_perfect_range",
    "host_restored_skip",
    "restore_guided_ranged_read",
    "pretool_ranged_steer",
    "pretool_outline_substitute",
    "codemap_lookup",
    "combined_zero_loss_lever",
)

ALLOWED_REREAD_STRINGS: frozenset[str] = frozenset(
    {
        "section_4_reread_skepticism",
        "overview", "total_reread_events", "early_epoch_events", "late_epoch_events",
        "whole_file_events", "ranged_events", "code_events", "noncode_events",
        "codemap_supported_events", "total_arrival_tokens", "total_carried_tokens",
        "total_arrival_units", "total_carry_units", "total_units", "pct_of_bill",
        "carry_share_pct", "code_pct_of_bill", "noncode_pct_of_bill",
        "codemap_supported_pct_of_bill",
        "size_distribution_tokens", "total_units_distribution",
        "turns_carried_distribution",
        "min", "p25", "p50", "p75", "p90", "max", "mean", "token_weighted_mean",
        "by_size_bucket", "by_turn_bucket",
        "concentration", "sessions_with_rereads", "sessions_for_80pct_units",
        "sessions_for_80pct_share_of_compacted", "sessions_for_80pct_share_of_rereading",
        "events_for_80pct_units", "top1_session_pct_of_reread_units",
        "top2_sessions_pct_of_reread_units", "top3_sessions_pct_of_reread_units",
        "top1_event_pct_of_reread_units", "top3_events_pct_of_reread_units",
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
        "noncode_steer_floor",
    }
    | {k for k, _, _ in SIZE_BUCKETS}
    | {k for k, _, _ in TURN_BUCKETS}
    | set(IDENTITY_CLASSES)
    | set(UTILIZATION_BANDS)
    | set(OPTION_NAMES)
)


def _pct(part: float, whole: float) -> float:
    return round((part * 100.0 / whole), 2) if whole > 0 else 0.0


def _sha256_short(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:20]


def _norm_path(raw: Any) -> str:
    if not isinstance(raw, str):
        return ""
    p = raw.strip().replace("\\", "/")
    return p.lower()


def _parse_read_lines(raw: str, offset: int = 0) -> list[tuple[int, str]]:
    """Strip Read line-number gutters (e.g. '   12->code') into [(line_no, text)]."""
    if not raw:
        return []
    raw_lines = raw.splitlines()
    parsed: list[tuple[int, str]] = []
    matched = 0
    for ln in raw_lines:
        m = _READ_GUTTER_RE.match(ln)
        if m:
            matched += 1
            parsed.append((int(m.group(1)), m.group(2)))
    if raw_lines and matched >= max(1, int(len(raw_lines) * 0.6)):
        return parsed
    start = offset if offset > 0 else 1
    return [(start + idx, ln) for idx, ln in enumerate(raw_lines)]


def _normalized_body_hash(lines: Sequence[tuple[int, str]]) -> str:
    if not lines:
        return ""
    return _sha256_short("\n".join(text for _, text in lines))


def _extract_defs(lines: Sequence[tuple[int, str]]) -> dict[str, tuple[int, int]]:
    """Map defined symbol names -> approximate (start_line, end_line) span."""
    defs: list[tuple[str, int]] = []
    for lno, text in lines:
        for pat in _DEF_PATTERNS:
            m = pat.match(text)
            if m:
                defs.append((m.group(1), lno))
                break
    out: dict[str, tuple[int, int]] = {}
    last_line = lines[-1][0] if lines else 1
    for idx, (sym, start_ln) in enumerate(defs):
        if sym in out:
            continue
        next_ln = defs[idx + 1][1] - 1 if idx + 1 < len(defs) else last_line
        end_ln = min(last_line, max(start_ln, min(next_ln, start_ln + 60)))
        out[sym] = (start_ln, end_ln)
    return out


def _match_edit_lines(lines: Sequence[tuple[int, str]], old_string: str) -> list[tuple[int, int]]:
    """Locate exact line span(s) of Edit old_string inside parsed file lines."""
    if not lines or not old_string:
        return []
    needle = old_string.splitlines()
    if not needle:
        return []
    hay = [text for _, text in lines]
    n_len = len(needle)
    spans: list[tuple[int, int]] = []
    for i in range(0, len(hay) - n_len + 1):
        if hay[i] == needle[0] and hay[i:i + n_len] == needle:
            spans.append((lines[i][0], lines[i + n_len - 1][0]))
            if len(spans) >= 4:
                break
    if spans:
        return spans
    # Fallback: stripped first line match (handles indentation normalization).
    first_s = needle[0].strip()
    if len(first_s) >= 12:
        for i, h in enumerate(hay):
            if first_s in h:
                end_i = min(len(lines) - 1, i + n_len - 1)
                spans.append((lines[i][0], lines[end_i][0]))
                break
    return spans


def _merge_spans(spans: Sequence[tuple[int, int]], *, pad: int = 0, min_ln: int = 1, max_ln: int = 10**7) -> list[tuple[int, int]]:
    if not spans:
        return []
    expanded = sorted(
        (max(min_ln, a - pad), min(max_ln, max(a, b) + pad))
        for a, b in spans
        if a > 0
    )
    if not expanded:
        return []
    merged: list[list[int]] = [[expanded[0][0], expanded[0][1]]]
    for a, b in expanded[1:]:
        if a <= merged[-1][1] + 1:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    return [(x[0], x[1]) for x in merged]


def _span_line_count(spans: Sequence[tuple[int, int]]) -> int:
    return sum(max(0, b - a + 1) for a, b in _merge_spans(spans))


def _spans_covered(needed: Sequence[tuple[int, int]], budget: Sequence[tuple[int, int]]) -> bool:
    """Return True iff every line in `needed` is contained in `budget`."""
    if not needed:
        return True
    if not budget:
        return False
    m_budget = _merge_spans(budget)
    for na, nb in _merge_spans(needed):
        ok = any(ba <= na and nb <= bb for ba, bb in m_budget)
        if not ok:
            return False
    return True


def _percentiles(values: Sequence[float]) -> dict[str, float]:
    if not values:
        return {"min": 0.0, "p25": 0.0, "p50": 0.0, "p75": 0.0, "p90": 0.0, "max": 0.0, "mean": 0.0}
    s = sorted(float(v) for v in values)
    n = len(s)

    def _q(p: float) -> float:
        idx = (n - 1) * p
        lo = int(math.floor(idx))
        hi = min(n - 1, lo + 1)
        frac = idx - lo
        return round(s[lo] * (1.0 - frac) + s[hi] * frac, 2)

    return {
        "min": round(s[0], 2),
        "p25": _q(0.25),
        "p50": _q(0.50),
        "p75": _q(0.75),
        "p90": _q(0.90),
        "max": round(s[-1], 2),
        "mean": round(sum(s) / float(n), 2),
    }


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
    is_whole_file: bool
    offset: int
    limit: int
    arrival_tokens: int
    total_lines: int
    line_min: int
    line_max: int
    body_hash: str
    content_identity: str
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
    # Billing state (filled in _evaluate_usage)
    prefix_tokens_at_turn: int = 0
    arrival_mult: float = MULT_WRITE_1H
    carry_mults: list[float] = field(default_factory=list)
    turns_carried: int = 0

    @property
    def is_code(self) -> bool:
        return self.ext in _CODE_SUFFIXES

    @property
    def is_codemap_supported(self) -> bool:
        return self.ext in _CODEMAP_SUFFIXES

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
        used_n = _span_line_count(self.used_spans())
        return min(1.0, float(used_n) / float(self.total_lines))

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
        n_lines = _span_line_count(spans)
        ratio = min(1.0, float(n_lines) / float(self.total_lines))
        return max(40, int(math.ceil(self.arrival_tokens * ratio)))


class ReReadTracker:
    """Tracks pre-compact file reads/edits and post-compact re-reads + follow-up line usage."""

    def __init__(self, session_idx: int) -> None:
        self.session_idx = session_idx
        self._epoch_full: int = 0
        self._epoch_turn: int = 0
        self._cur_req_idx: int = -1
        self._prior_files: dict[str, PriorFileState] = {}
        self._epoch_host_file_hashes: dict[tuple[int, str], str] = {}
        self.events: list[PostCompactReReadEvent] = []
        self._active_by_path: dict[str, list[PostCompactReReadEvent]] = {}

    def on_boundary(self, btype: str, epoch_full: int) -> None:
        if btype == "full_compaction":
            self._epoch_full = epoch_full
            self._epoch_turn = 0
            self._active_by_path.clear()

    def on_request(self, req_idx: int, epoch_full: int) -> None:
        self._cur_req_idx = req_idx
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
        raw_p = args.get("file_path") or args.get("path")
        np = _norm_path(raw_p)
        if not np:
            return

        if name in ("Edit", "MultiEdit", "Write", "NotebookEdit"):
            # Pre-compaction or cross-epoch: record edit against prior file state.
            pf = self._prior_files.get(np)
            if pf is not None:
                pf.edited_since_last_read = True
                if name == "Edit" and pf.last_lines:
                    old_s = str(args.get("old_string") or "")
                    pf.working_spans = _merge_spans(
                        pf.working_spans + _match_edit_lines(pf.last_lines, old_s)
                    )
                elif name == "MultiEdit" and pf.last_lines:
                    edits = args.get("edits") if isinstance(args.get("edits"), list) else []
                    for ed in edits:
                        if isinstance(ed, Mapping):
                            pf.working_spans = _merge_spans(
                                pf.working_spans + _match_edit_lines(pf.last_lines, str(ed.get("old_string") or ""))
                            )
            # Post-compaction: record line spans edited against active re-reads in this epoch.
            for ev in self._active_by_path.get(np, ()):
                if ev.epoch_full != self._epoch_full:
                    continue
                if name == "Write":
                    ev.full_rewrite = True
                elif name == "Edit":
                    old_s = str(args.get("old_string") or "")
                    spans = _match_edit_lines(ev.lines, old_s)
                    if spans:
                        ev.edited_spans.extend(spans)
                    else:
                        ev.path_mentioned_later = True
                elif name == "MultiEdit":
                    edits = args.get("edits") if isinstance(args.get("edits"), list) else []
                    for ed in edits:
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

    def on_read_result(self, args: Mapping[str, Any], raw: str) -> None:
        if not isinstance(args, Mapping):
            return
        np = _norm_path(args.get("file_path") or args.get("path"))
        if not np:
            return
        try:
            off = int(args.get("offset") or 0)
        except (TypeError, ValueError):
            off = 0
        try:
            lim = int(args.get("limit") or 0)
        except (TypeError, ValueError):
            lim = 0
        is_full = (off <= 0 and lim <= 0)
        tok = _replay.estimate(raw)
        lines = _parse_read_lines(raw, off)
        bhash = _normalized_body_hash(lines)
        ext = Path(np).suffix.lower()
        line_min = lines[0][0] if lines else (off if off > 0 else 1)
        line_max = lines[-1][0] if lines else max(line_min, line_min + max(0, lim - 1))

        prior = self._prior_files.get(np)
        if self._epoch_full > 0 and prior is not None and prior.last_read_epoch < self._epoch_full and tok > 0:
            host_hash = self._epoch_host_file_hashes.get((self._epoch_full, np), "")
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

            ev = PostCompactReReadEvent(
                session_idx=self.session_idx,
                epoch_full=self._epoch_full,
                epoch_turn=self._epoch_turn,
                arrival_req_idx=self._cur_req_idx + 1,
                norm_path=np,
                basename_low=np.rsplit("/", 1)[-1],
                ext=ext,
                is_whole_file=is_full,
                offset=off,
                limit=lim,
                arrival_tokens=tok,
                total_lines=len(lines),
                line_min=line_min,
                line_max=line_max,
                body_hash=bhash,
                content_identity=identity,
                precompact_working_spans=_merge_spans(prior.working_spans),
                lines=lines,
                defs=_extract_defs(lines),
            )
            self.events.append(ev)
            self._active_by_path.setdefault(np, []).append(ev)

        # Update prior-file record for future compaction epochs.
        new_spans = list(prior.working_spans) if prior is not None else []
        if not is_full and lines:
            new_spans = _merge_spans(new_spans + [(line_min, line_max)])
        if prior is None or self._epoch_full >= prior.last_read_epoch:
            same_epoch_prior = (prior is not None and prior.last_read_epoch == self._epoch_full)
            keep_full_hash = bhash if is_full else (prior.full_body_hash if same_epoch_prior else "")
            keep_edited = False if is_full else (prior.edited_since_last_read if same_epoch_prior else False)
            self._prior_files[np] = PriorFileState(
                norm_path=np,
                ext=ext,
                last_read_epoch=self._epoch_full,
                last_read_is_full=is_full or (prior.last_read_is_full if same_epoch_prior else False),
                last_body_hash=bhash or (prior.last_body_hash if prior else ""),
                full_body_hash=keep_full_hash,
                last_line_count=len(lines) or (prior.last_line_count if prior else 0),
                last_tokens=tok or (prior.last_tokens if prior else 0),
                last_lines=lines if is_full or not (prior and prior.last_lines) else prior.last_lines,
                working_spans=new_spans,
                edited_since_last_read=keep_edited,
            )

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

            # Inspect searchable text in arrival + later turns of this epoch for line citations & symbol refs.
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
                    # Look for line numbers near basename mentions.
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


def _score_outline_like(
    opt: dict[str, Any], ev: PostCompactReReadEvent, T: int, M: float, ext_turn: float,
    band: str, used_frac: float, used_sp: list[tuple[int, int]], out_tok: int,
    *, range_cap: float = 0.40, pad: int = 25, check_net: bool = False, allow_ref_only: bool = True,
) -> None:
    opt["eligible_events"] += 1
    ovh = ext_turn + out_tok * M
    if band == "unused_0pct" or (allow_ref_only and not ev.edited_spans and used_frac < 0.15):
        opt["hit_events"] += 1
        opt["gross_saved_units"] += T * M
        opt["overhead_units"] += ovh
        opt["net_saved_units"] += T * M - ovh
    elif used_frac < range_cap:
        R = ev.estimate_range_tokens(_merge_spans(used_sp, pad=pad, min_ln=ev.line_min, max_ln=ev.line_max))
        total_ovh = ovh + R * M
        if (not check_net) or (T * M > total_ovh):
            opt["hit_events"] += 1
            opt["gross_saved_units"] += T * M
            opt["overhead_units"] += total_ovh
            opt["net_saved_units"] += T * M - total_ovh
        else:
            opt["widen_or_miss_events"] += 1
            opt["widen_penalty_units"] += ovh
            opt["net_saved_units"] -= ovh
    else:
        opt["widen_or_miss_events"] += 1
        opt["insist_events"] += 1
        opt["widen_penalty_units"] += ovh
        opt["net_saved_units"] -= ovh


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
        T, M, ext_turn = ev.arrival_tokens, ev.mult_sum, _extra_turn_cost(ev.prefix_tokens_at_turn)
        used_sp, used_frac, band = ev.used_spans(), ev.used_line_fraction(), ev.utilization_band()
        unchanged = ev.content_identity in ("host_already_restored_identical", "byte_identical_whole")
        padded_work = _merge_spans(ev.precompact_working_spans, pad=RANGE_PAD_LINES, min_ln=ev.line_min, max_ln=ev.line_max)
        work_tok = ev.estimate_range_tokens(padded_work) if padded_work else 0
        work_fits = bool(padded_work) and work_tok <= int(T * 0.60)
        work_covers_used = bool(padded_work) and (band == "unused_0pct" or _spans_covered(used_sp, padded_work))

        # 1. oracle_perfect_range
        opt = acc["oracle_perfect_range"]
        if band != "whole_file_75plus":
            opt["eligible_events"] += 1
            if band == "unused_0pct":
                opt["hit_events"] += 1
                opt["gross_saved_units"] += T * M
                opt["net_saved_units"] += T * M
            else:
                R = ev.estimate_range_tokens(_merge_spans(used_sp, pad=20, min_ln=ev.line_min, max_ln=ev.line_max))
                if R < T:
                    opt["hit_events"] += 1
                    opt["gross_saved_units"] += (T - R) * M
                    opt["net_saved_units"] += (T - R) * M

        # 2. host_restored_skip
        opt = acc["host_restored_skip"]
        if ev.content_identity == "host_already_restored_identical" and T >= 1000:
            ovh = ext_turn + HOST_SKIP_DENY_TOKENS * M
            opt["eligible_events"] += 1; opt["hit_events"] += 1
            opt["gross_saved_units"] += T * M; opt["overhead_units"] += ovh; opt["net_saved_units"] += T * M - ovh

        # 3. restore_guided_ranged_read (0 extra turn on hit; widen penalty on miss)
        opt = acc["restore_guided_ranged_read"]
        if unchanged and work_fits:
            opt["eligible_events"] += 1
            hint_ovh = RESTORE_HINT_TOKENS * M
            opt["overhead_units"] += hint_ovh
            if work_covers_used:
                opt["hit_events"] += 1; opt["gross_saved_units"] += (T - work_tok) * M
                opt["net_saved_units"] += (T - work_tok) * M - hint_ovh
            else:
                pen = ext_turn + work_tok * M + hint_ovh
                opt["widen_or_miss_events"] += 1; opt["widen_penalty_units"] += pen; opt["net_saved_units"] -= pen

        # 4. pretool_ranged_steer
        opt = acc["pretool_ranged_steer"]
        if unchanged and T >= MIN_STEER_TOKENS and work_fits:
            opt["eligible_events"] += 1
            steer_ovh = ext_turn + STEER_DENY_TOKENS * M
            if work_covers_used:
                opt["hit_events"] += 1; opt["gross_saved_units"] += (T - work_tok) * M
                opt["overhead_units"] += steer_ovh; opt["net_saved_units"] += (T - work_tok) * M - steer_ovh
            elif band in ("broad_40_75pct", "whole_file_75plus"):
                opt["widen_or_miss_events"] += 1; opt["insist_events"] += 1
                opt["widen_penalty_units"] += steer_ovh; opt["net_saved_units"] -= steer_ovh
            else:
                pen = steer_ovh + ext_turn + work_tok * M
                opt["widen_or_miss_events"] += 1; opt["widen_penalty_units"] += pen; opt["net_saved_units"] -= pen

        # 5. pretool_outline_substitute
        if unchanged and ev.is_code and T >= MIN_OUTLINE_TOKENS:
            out_tok = min(MAX_OUTLINE_TOKENS, max(120, int(T * OUTLINE_RATIO)))
            if out_tok <= int(T * 0.33):
                _score_outline_like(acc["pretool_outline_substitute"], ev, T, M, ext_turn, band, used_frac, used_sp, out_tok, check_net=True)

        # 6. codemap_lookup (Python / JS / TS only)
        if unchanged and ev.is_codemap_supported and T >= MIN_OUTLINE_TOKENS:
            cm_tok = min(800, max(100, int(T * 0.18)))
            if cm_tok <= int(T * 0.33):
                _score_outline_like(acc["codemap_lookup"], ev, T, M, ext_turn, band, used_frac, used_sp, cm_tok)

        # 7. combined_zero_loss_lever
        opt = acc["combined_zero_loss_lever"]
        if ev.content_identity == "host_already_restored_identical" and T >= 1000:
            ovh = ext_turn + HOST_SKIP_DENY_TOKENS * M
            opt["eligible_events"] += 1; opt["hit_events"] += 1
            opt["gross_saved_units"] += T * M; opt["overhead_units"] += ovh; opt["net_saved_units"] += T * M - ovh
        elif unchanged and work_fits and T >= MIN_STEER_TOKENS:
            opt["eligible_events"] += 1
            hint_ovh = RESTORE_HINT_TOKENS * M
            if work_covers_used:
                opt["hit_events"] += 1; opt["gross_saved_units"] += (T - work_tok) * M
                opt["overhead_units"] += hint_ovh; opt["net_saved_units"] += (T - work_tok) * M - hint_ovh
            else:
                pen = ext_turn + work_tok * M + hint_ovh
                opt["widen_or_miss_events"] += 1; opt["widen_penalty_units"] += pen; opt["net_saved_units"] -= pen
        elif unchanged and ev.is_code and T >= MIN_STEER_TOKENS:
            out_tok = min(MAX_OUTLINE_TOKENS, max(140, int(T * OUTLINE_RATIO)))
            if out_tok <= int(T * 0.33):
                _score_outline_like(opt, ev, T, M, ext_turn, band, used_frac, used_sp, out_tok)
        elif unchanged and (not ev.is_code) and T >= NONCODE_STEER_FLOOR:
            _score_outline_like(opt, ev, T, M, ext_turn, band, used_frac, used_sp, STEER_DENY_TOKENS, range_cap=0.25, pad=30, allow_ref_only=False)

    for o in acc.values():
        for k in ("gross_saved_units", "overhead_units", "widen_penalty_units", "net_saved_units"):
            o[k] = round(o[k], 2)
        o["net_pct_of_bill"] = _pct(o["net_saved_units"], main_bill)
        o["net_pct_of_reread_units"] = _pct(o["net_saved_units"], total_reread_u)
        o["miss_rate_pct"] = _pct(o["widen_or_miss_events"], o["eligible_events"])
    return acc


def build_skepticism_report(
    events: Sequence[PostCompactReReadEvent], *, main_bill: float, compacted_sessions: int,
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

    def _mk_buckets(keys: Sequence[str]) -> dict[str, dict[str, Any]]:
        return {k: {"events": 0, "arrival_tokens": 0, "total_units": 0.0, "pct_of_reread_units": 0.0, "pct_of_bill": 0.0} for k in keys}

    size_b = _mk_buckets([k for k, _, _ in SIZE_BUCKETS])
    turn_b = _mk_buckets([k for k, _, _ in TURN_BUCKETS])
    id_b = _mk_buckets(IDENTITY_CLASSES)
    util_b = _mk_buckets(UTILIZATION_BANDS)

    by_sess_units: dict[int, float] = {}
    edited_ev = ref_only_ev = unused_ev = in_range_ev = out_range_ev = 0
    weighted_used_num = 0.0
    used_fracs: list[float] = []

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

    for group in (size_b, turn_b, id_b, util_b):
        for b in group.values():
            b["total_units"] = round(b["total_units"], 2)
            b["pct_of_reread_units"] = _pct(b["total_units"], total_u)
            b["pct_of_bill"] = _pct(b["total_units"], main_bill)

    sess_sorted = sorted(by_sess_units.values(), reverse=True)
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
            "total_arrival_tokens": total_arr_tok, "total_carried_tokens": total_carry_tok,
            "total_arrival_units": round(total_arr_u, 2), "total_carry_units": round(total_carry_u, 2),
            "total_units": round(total_u, 2), "pct_of_bill": _pct(total_u, main_bill),
            "carry_share_pct": _pct(total_carry_u, total_u), "code_pct_of_bill": _pct(code_u, main_bill),
            "noncode_pct_of_bill": _pct(noncode_u, main_bill), "codemap_supported_pct_of_bill": _pct(cm_u, main_bill),
        },
        "size_distribution_tokens": _percentiles([e.arrival_tokens for e in events]),
        "total_units_distribution": _percentiles([e.total_units for e in events]),
        "turns_carried_distribution": turns_dist, "by_size_bucket": size_b, "by_turn_bucket": turn_b,
        "concentration": {
            "sessions_with_rereads": len(sess_sorted), "sessions_for_80pct_units": sess_80,
            "sessions_for_80pct_share_of_compacted": _pct(sess_80, compacted_sessions),
            "sessions_for_80pct_share_of_rereading": _pct(sess_80, len(sess_sorted)),
            "events_for_80pct_units": ev_80, "top1_session_pct_of_reread_units": _pct(sum(sess_sorted[:1]), total_u),
            "top2_sessions_pct_of_reread_units": _pct(sum(sess_sorted[:2]), total_u),
            "top3_sessions_pct_of_reread_units": _pct(sum(sess_sorted[:3]), total_u),
            "top1_event_pct_of_reread_units": _pct(sum(ev_sorted[:1]), total_u),
            "top3_events_pct_of_reread_units": _pct(sum(ev_sorted[:3]), total_u),
        },
        "by_content_identity": id_b, "by_utilization_band": util_b,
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
            "min_steer_tokens": MIN_STEER_TOKENS, "noncode_steer_floor": NONCODE_STEER_FLOOR,
        },
    }


def format_skepticism_section(s4: Mapping[str, Any]) -> list[str]:
    ov = s4["overview"]
    sd = s4["size_distribution_tokens"]
    td = s4["turns_carried_distribution"]
    co = s4["concentration"]
    us = s4["utilization_summary"]
    lines = [
        "",
        "4. Post-Compact File Re-Read Skepticism & Honest Option Pricing",
        f"  events={ov['total_reread_events']} (early={ov['early_epoch_events']}, late={ov['late_epoch_events']}, "
        f"whole={ov['whole_file_events']}, ranged={ov['ranged_events']}, code={ov['code_events']}, "
        f"noncode={ov['noncode_events']}, codemap={ov['codemap_supported_events']})",
        f"  cost: arr_tok={ov['total_arrival_tokens']} carry_tok={ov['total_carried_tokens']} "
        f"arr_u={ov['total_arrival_units']:.2f} carry_u={ov['total_carry_units']:.2f} "
        f"({ov['carry_share_pct']:.1f}% carry) total_u={ov['total_units']:.2f} ({ov['pct_of_bill']:.2f}% of bill; "
        f"code={ov['code_pct_of_bill']:.2f}%, noncode={ov['noncode_pct_of_bill']:.2f}%, codemap={ov['codemap_supported_pct_of_bill']:.2f}%)",
        f"  size_tok: min={sd['min']:.0f} p25={sd['p25']:.0f} p50={sd['p50']:.0f} p75={sd['p75']:.0f} "
        f"p90={sd['p90']:.0f} max={sd['max']:.0f} mean={sd['mean']:.0f}",
        f"  turns_carried: min={td['min']:.0f} p50={td['p50']:.0f} p90={td['p90']:.0f} max={td['max']:.0f} "
        f"mean={td['mean']:.1f} tok_weighted_mean={td['token_weighted_mean']:.1f}",
        f"  concentration: sessions={co['sessions_with_rereads']}, 80pct_sessions={co['sessions_for_80pct_units']} "
        f"({co['sessions_for_80pct_share_of_compacted']:.1f}% of compacted), 80pct_events={co['events_for_80pct_units']}, "
        f"top1_sess={co['top1_session_pct_of_reread_units']:.1f}%, top2_sess={co['top2_sessions_pct_of_reread_units']:.1f}%, "
        f"top1_ev={co['top1_event_pct_of_reread_units']:.1f}%",
        "  content_identity:",
    ]
    for cid in IDENTITY_CLASSES:
        b = s4["by_content_identity"][cid]
        if b["events"] > 0:
            lines.append(
                f"    {cid:32} ev={b['events']:4} arr_tok={b['arrival_tokens']:9} "
                f"units={b['total_units']:10.2f} reread_share={b['pct_of_reread_units']:5.1f}% bill={b['pct_of_bill']:5.2f}%"
            )
    lines.append(
        f"  utilization: edited={us['edited_events']} ref_only={us['referenced_only_events']} "
        f"unused={us['unused_events']} in_precompact_range={us['used_within_precompact_range_events']} "
        f"out_of_range={us['used_outside_precompact_range_events']} "
        f"mean_used_lines={us['mean_used_line_pct']:.1f}% tok_weighted={us['token_weighted_used_line_pct']:.1f}%"
    )
    for ub_name in UTILIZATION_BANDS:
        b = s4["by_utilization_band"][ub_name]
        if b["events"] > 0:
            lines.append(
                f"    {ub_name:26} ev={b['events']:4} arr_tok={b['arrival_tokens']:9} "
                f"units={b['total_units']:10.2f} reread_share={b['pct_of_reread_units']:5.1f}% bill={b['pct_of_bill']:5.2f}%"
            )
    lines.append("  honest_option_pricing (net of extra-turn, guidance, and widen-or-insist penalties):")
    for opt_name in OPTION_NAMES:
        o = s4["option_pricing"][opt_name]
        lines.append(
            f"    {opt_name:28} elig={o['eligible_events']:3} hit={o['hit_events']:3} "
            f"miss={o['widen_or_miss_events']:3} gross={o['gross_saved_units']:10.2f} "
            f"ovh={o['overhead_units']:9.2f} pen={o['widen_penalty_units']:9.2f} "
            f"net={o['net_saved_units']:10.2f} ({o['net_pct_of_bill']:5.2f}% of bill)"
        )
    return lines
